"""Visualizador de PDF embutido para a bandeja do POSvirtual.

No Linux usa GTK 3 + pypdfium2; no Windows usa Tkinter + pypdfium2.

Uso pela bandeja::

    from .pdf_viewer import open_pdf

    open_pdf(path, notify=self._notify)   # notify(título, corpo), como TrayAgent._notify

Linux: ``open_pdf`` abre uma janela GTK não modal e retorna em seguida; o laço
GTK da bandeja a mantém ativa. O pypdfium2 e o GTK são importados somente dentro
de ``open_pdf``, sob demanda: a ausência deles gera uma exceção (ImportError ou
RuntimeError) que a bandeja trata avisando o usuário e abrindo o PDF no
visualizador do sistema.

Windows: a janela Tkinter roda em uma thread própria (com seu próprio laço), de
modo que ``open_pdf`` não bloqueia a bandeja; a função só retorna depois que a
janela foi criada e a primeira página foi renderizada. Tkinter e pypdfium2 também
são importados sob demanda.

Em ambas as plataformas, falhas ao abrir o documento, ao iniciar a interface
gráfica ou ao renderizar a primeira página são propagadas como exceção, antes de
qualquer janela ficar visível.
"""
from __future__ import annotations

import base64
import io
import logging
import math
import os
import threading
from pathlib import Path
from typing import Callable, Optional

LOG = logging.getLogger("posvirtual.pdf_viewer")

__all__ = ["open_pdf"]

NotifyCallback = Callable[[str, str], None]

# 100% de zoom corresponde a 96 dpi (1 ponto PDF = 96/72 pixels).
BASE_SCALE = 96.0 / 72.0
ZOOM_MIN = 0.25
ZOOM_MAX = 4.0
ZOOM_STEPS = (0.25, 0.5, 0.75, 1.0, 1.25, 1.5, 2.0, 3.0, 4.0)
# Cupons podem ter até ~20 mil px de altura: limita a página renderizada para
# não esgotar a memória nem ultrapassar o limite de superfícies do cairo.
MAX_RENDER_PIXELS = 25_000_000
MAX_RENDER_SIDE = 30_000

# Janelas abertas; mantém as referências enquanto os documentos estão em uso.
_OPEN_VIEWERS: set["_PdfViewer"] = set()


def _load_gtk():
    """Devolve (Gtk, Gdk, GdkPixbuf, GLib) ou levanta RuntimeError."""
    try:
        import gi

        gi.require_version("Gtk", "3.0")
        gi.require_version("GdkPixbuf", "2.0")
        from gi.repository import Gdk, GdkPixbuf, GLib, Gtk
    except (ImportError, ValueError) as exc:
        raise RuntimeError("O visualizador embutido requer python3-gi e o GTK 3.") from exc
    if Gdk.Display.get_default() is None:
        raise RuntimeError("Não há sessão gráfica disponível para o visualizador embutido.")
    return Gtk, Gdk, GdkPixbuf, GLib


def _safe_close(resource) -> None:
    """Libera páginas, bitmaps e documentos do pypdfium2 sem propagar erros."""
    if resource is None:
        return
    try:
        resource.close()
    except Exception:
        LOG.exception("Falha ao liberar recurso do PDF")


def _notify(notify: Optional[NotifyCallback], title: str, body: str) -> None:
    if notify is None:
        LOG.warning("%s — %s", title, body)
        return
    try:
        notify(title, body)
    except Exception:  # o callback é externo; nunca deve derrubar o visualizador
        LOG.exception("Falha ao enviar a notificação: %s", title)


class _PdfViewer:
    """Janela GTK 3 com navegação entre páginas e zoom para um PDF local."""

    def __init__(self, path: Path, document, toolkit, notify: Optional[NotifyCallback] = None):
        self.Gtk, self.Gdk, self.GdkPixbuf, self.GLib = toolkit
        self.path = path
        self._document = document
        self._notify_callback = notify
        self._page_count = len(document)
        self._page_index = 0
        self._zoom = 1.0
        self._updating = False
        self._build_ui()

    # -- construção da interface ------------------------------------------

    def _build_ui(self) -> None:
        Gtk = self.Gtk
        self.window = Gtk.Window(title=f"{self.path.name} — POSvirtual")
        self.window.set_default_size(680, 860)

        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=0)
        bar = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
        bar.set_border_width(6)

        self.prev_button = Gtk.Button(label="◀ Anterior")
        self.prev_button.set_tooltip_text("Página anterior")
        self.prev_button.connect("clicked", lambda _b: self._go_to_page(self._page_index - 1))
        self.page_label = Gtk.Label()
        self.next_button = Gtk.Button(label="Próxima ▶")
        self.next_button.set_tooltip_text("Próxima página")
        self.next_button.connect("clicked", lambda _b: self._go_to_page(self._page_index + 1))

        zoom_out = Gtk.Button(label="−")
        zoom_out.set_tooltip_text("Reduzir zoom")
        zoom_out.connect("clicked", lambda _b: self._zoom_step(-1))
        self.zoom_label = Gtk.Label()
        zoom_in = Gtk.Button(label="+")
        zoom_in.set_tooltip_text("Aumentar zoom")
        zoom_in.connect("clicked", lambda _b: self._zoom_step(1))

        for widget in (self.prev_button, self.page_label, self.next_button):
            bar.pack_start(widget, False, False, 0)
        bar.pack_start(Gtk.Separator(orientation=Gtk.Orientation.VERTICAL), False, False, 6)
        for widget in (zoom_out, self.zoom_label, zoom_in):
            bar.pack_start(widget, False, False, 0)
        box.pack_start(bar, False, False, 0)

        self.message_label = Gtk.Label()
        self.message_label.set_no_show_all(True)
        self.message_label.set_visible(False)
        box.pack_start(self.message_label, False, False, 4)

        self.scrolled = Gtk.ScrolledWindow()
        self.scrolled.set_policy(Gtk.PolicyType.AUTOMATIC, Gtk.PolicyType.AUTOMATIC)
        self.image = Gtk.Image()
        self.image.set_halign(Gtk.Align.CENTER)
        self.image.set_valign(Gtk.Align.START)
        self.scrolled.add(self.image)
        box.pack_start(self.scrolled, True, True, 0)

        self.window.add(box)
        self.window.connect("key-press-event", self._on_key)
        self.window.connect("destroy", self._on_destroy)

    def show(self) -> None:
        self.window.show_all()
        self.window.present()

    def close(self) -> None:
        """Fecha a janela; os recursos do documento são liberados no destroy."""
        self.window.destroy()

    # -- renderização -------------------------------------------------------

    @staticmethod
    def _limit_scale(width_pt: float, height_pt: float, scale: float) -> float:
        scale = min(max(scale, ZOOM_MIN * BASE_SCALE), ZOOM_MAX * BASE_SCALE)
        width_px = max(width_pt * scale, 1.0)
        height_px = max(height_pt * scale, 1.0)
        limit = 1.0
        longest = max(width_px, height_px)
        if longest > MAX_RENDER_SIDE:
            limit = min(limit, MAX_RENDER_SIDE / longest)
        area = width_px * height_px
        if area > MAX_RENDER_PIXELS:
            limit = min(limit, math.sqrt(MAX_RENDER_PIXELS / area))
        return scale * limit

    def _to_pixbuf(self, pil_image):
        width, height = pil_image.size
        data = self.GLib.Bytes.new(pil_image.tobytes())
        return self.GdkPixbuf.Pixbuf.new_from_bytes(
            data, self.GdkPixbuf.Colorspace.RGB, False, 8, width, height, width * 3
        )

    def render(self, strict: bool = False) -> None:
        """Renderiza a página atual.

        Com ``strict=True`` (abertura inicial) a exceção é propagada, para que a
        bandeja use o visualizador do sistema. Depois que a janela já está
        visível, a falha é mostrada na própria janela e informada por ``notify``.
        """
        if self._document is None:
            return
        page = None
        bitmap = None
        try:
            page = self._document[self._page_index]
            width_pt, height_pt = page.get_size()
            scale = self._limit_scale(width_pt, height_pt, self._zoom * BASE_SCALE)
            self._zoom = scale / BASE_SCALE
            bitmap = page.render(scale=scale)
            pixbuf = self._to_pixbuf(bitmap.to_pil().convert("RGB"))
            self.image.set_from_pixbuf(pixbuf)
            self.message_label.set_visible(False)
        except Exception:
            if strict:
                raise
            LOG.exception("Falha ao renderizar a página %d de %s", self._page_index + 1, self.path)
            self.image.clear()
            self.message_label.set_text(f"Não foi possível exibir a página {self._page_index + 1}.")
            self.message_label.set_visible(True)
            _notify(
                self._notify_callback,
                "Não foi possível exibir a página",
                f"{self.path.name}: página {self._page_index + 1}",
            )
        finally:
            _safe_close(bitmap)
            _safe_close(page)
        self._sync_controls()

    def _sync_controls(self) -> None:
        self.page_label.set_text(f"Página {self._page_index + 1} de {self._page_count}")
        self.prev_button.set_sensitive(self._page_index > 0)
        self.next_button.set_sensitive(self._page_index < self._page_count - 1)
        self.zoom_label.set_text(f"{round(self._zoom * 100)}%")

    def _scroll_to_top(self) -> None:
        self.scrolled.get_vadjustment().set_value(0)

    def _restore_scroll(self, fraction: float) -> bool:
        vadj = self.scrolled.get_vadjustment()
        vadj.set_value(fraction * vadj.get_upper())
        return False

    # -- navegação e zoom ---------------------------------------------------

    def _go_to_page(self, index: int) -> None:
        index = max(0, min(index, self._page_count - 1))
        if index == self._page_index:
            return
        self._page_index = index
        self.render()
        self._scroll_to_top()

    def _set_zoom(self, zoom: float) -> None:
        zoom = min(max(zoom, ZOOM_MIN), ZOOM_MAX)
        if abs(zoom - self._zoom) < 1e-3:
            return
        vadj = self.scrolled.get_vadjustment()
        upper = vadj.get_upper()
        fraction = vadj.get_value() / upper if upper > 0 else 0.0
        self._zoom = zoom
        self.render()
        self.GLib.idle_add(self._restore_scroll, fraction)

    def _zoom_step(self, direction: int) -> None:
        if direction > 0:
            larger = [step for step in ZOOM_STEPS if step > self._zoom + 1e-3]
            self._set_zoom(larger[0] if larger else ZOOM_MAX)
        else:
            smaller = [step for step in ZOOM_STEPS if step < self._zoom - 1e-3]
            self._set_zoom(smaller[-1] if smaller else ZOOM_MIN)

    # -- eventos ------------------------------------------------------------

    def _on_key(self, _widget, event) -> bool:
        Gdk = self.Gdk
        key = event.keyval
        ctrl = bool(event.state & Gdk.ModifierType.CONTROL_MASK)
        if key == Gdk.KEY_Escape:
            self.close()
        elif ctrl and key in (Gdk.KEY_plus, Gdk.KEY_equal, Gdk.KEY_KP_Add):
            self._zoom_step(1)
        elif ctrl and key in (Gdk.KEY_minus, Gdk.KEY_KP_Subtract):
            self._zoom_step(-1)
        elif ctrl and key in (Gdk.KEY_0, Gdk.KEY_KP_0):
            self._set_zoom(1.0)
        elif ctrl and key == Gdk.KEY_Page_Up:
            self._go_to_page(self._page_index - 1)
        elif ctrl and key == Gdk.KEY_Page_Down:
            self._go_to_page(self._page_index + 1)
        else:
            return False
        return True

    def _on_destroy(self, _widget) -> None:
        """Libera imagem e documento ao fechar a janela."""
        document = self._document
        self._document = None
        try:
            self.image.clear()
        except Exception:
            LOG.exception("Falha ao limpar a imagem do visualizador")
        _safe_close(document)
        _OPEN_VIEWERS.discard(self)


# ---------------------------------------------------------------------------
# Backend Windows (Tkinter + pypdfium2)
# ---------------------------------------------------------------------------

FIT_MARGIN_PX = 24
TK_STARTUP_TIMEOUT_SECONDS = 15.0

# O PDFium não é thread-safe: toda chamada ao pypdfium2 no backend Windows é serializada.
_PDFIUM_LOCK = threading.RLock()
_OPEN_TK_LOCK = threading.Lock()
# Janelas Tkinter abertas; mantém as referências enquanto as threads estão ativas.
_OPEN_TK_VIEWERS: set["_TkPdfViewer"] = set()


def _render_page_image(document, index: int, zoom: float):
    """Renderiza a página ``index`` e devolve (imagem PIL RGB, zoom efetivo). Propaga erros."""
    page = None
    bitmap = None
    with _PDFIUM_LOCK:
        try:
            page = document[index]
            width_pt, height_pt = page.get_size()
            scale = _PdfViewer._limit_scale(width_pt, height_pt, zoom * BASE_SCALE)
            bitmap = page.render(scale=scale)
            image = bitmap.to_pil().convert("RGB")  # cópia independente do buffer do bitmap
        finally:
            _safe_close(bitmap)
            _safe_close(page)
    return image, scale / BASE_SCALE


class _TkStartup:
    """Sincroniza a thread chamadora com a thread da janela Tkinter."""

    def __init__(self) -> None:
        self.ready = threading.Event()
        self.cancelled = threading.Event()
        self.error: Optional[BaseException] = None


class _TkPdfViewer:
    """Janela Tkinter com navegação entre páginas e zoom. Usada apenas na thread da janela."""

    def __init__(self, tk, ttk, path: Path, document, first_image, first_zoom: float,
                 notify: Optional[NotifyCallback] = None):
        self.tk = tk
        self.ttk = ttk
        self.path = path
        self._document = document
        self._notify_callback = notify
        with _PDFIUM_LOCK:
            self._page_count = len(document)
        self._page_index = 0
        self._zoom = first_zoom
        self._photo = None
        self._image_size = (0, 0)
        self._released = False
        self.root = tk.Tk()  # TclError se não houver sessão gráfica
        try:
            self._build_ui()
            self._show_image(first_image)
            self._sync_controls()
            self._bring_to_front()
        except BaseException:
            self.destroy_root()
            raise

    # -- construção da interface ------------------------------------------

    def _build_ui(self) -> None:
        tk, ttk = self.tk, self.ttk
        root = self.root
        root.title(f"{self.path.name} — POSvirtual")
        root.geometry("680x860")
        root.minsize(420, 320)
        root.protocol("WM_DELETE_WINDOW", self.close)

        toolbar = ttk.Frame(root, padding=6)
        toolbar.pack(side="top", fill="x")
        self.prev_button = ttk.Button(
            toolbar, text="◀ Anterior", command=lambda: self._go_to_page(self._page_index - 1)
        )
        self.page_label = ttk.Label(toolbar, width=18, anchor="center")
        self.next_button = ttk.Button(
            toolbar, text="Próxima ▶", command=lambda: self._go_to_page(self._page_index + 1)
        )
        self.prev_button.pack(side="left", padx=2)
        self.page_label.pack(side="left", padx=2)
        self.next_button.pack(side="left", padx=2)
        ttk.Separator(toolbar, orient="vertical").pack(side="left", fill="y", padx=8)
        zoom_out = ttk.Button(toolbar, text="−", width=3, command=lambda: self._zoom_step(-1))
        self.zoom_label = ttk.Label(toolbar, width=6, anchor="center")
        zoom_in = ttk.Button(toolbar, text="+", width=3, command=lambda: self._zoom_step(1))
        zoom_reset = ttk.Button(toolbar, text="100%", width=6, command=lambda: self._set_zoom(1.0))
        zoom_fit = ttk.Button(toolbar, text="Ajustar à largura", command=self._fit_width)
        for widget in (zoom_out, self.zoom_label, zoom_in, zoom_reset, zoom_fit):
            widget.pack(side="left", padx=2)

        self.message_label = ttk.Label(root, foreground="#b00020", anchor="center")

        self.body = ttk.Frame(root)
        self.body.pack(side="top", fill="both", expand=True)
        self.canvas = tk.Canvas(
            self.body, highlightthickness=0, background="#e6e6e6",
            yscrollincrement=48, xscrollincrement=48,
        )
        vbar = ttk.Scrollbar(self.body, orient="vertical", command=self.canvas.yview)
        hbar = ttk.Scrollbar(self.body, orient="horizontal", command=self.canvas.xview)
        self.canvas.configure(yscrollcommand=vbar.set, xscrollcommand=hbar.set)
        self.canvas.grid(row=0, column=0, sticky="nsew")
        vbar.grid(row=0, column=1, sticky="ns")
        hbar.grid(row=1, column=0, sticky="ew")
        self.body.rowconfigure(0, weight=1)
        self.body.columnconfigure(0, weight=1)
        self._image_item = self.canvas.create_image(0, 0, anchor="nw")

        self.canvas.bind("<Configure>", lambda _e: self._layout())
        root.bind("<MouseWheel>", self._on_wheel)
        root.bind("<Escape>", lambda _e: self.close())
        for sequence in ("<Control-plus>", "<Control-equal>", "<Control-KP_Add>"):
            root.bind(sequence, lambda _e: self._zoom_step(1))
        for sequence in ("<Control-minus>", "<Control-KP_Subtract>"):
            root.bind(sequence, lambda _e: self._zoom_step(-1))
        root.bind("<Control-Key-0>", lambda _e: self._set_zoom(1.0))
        root.bind("<Control-Prior>", lambda _e: self._go_to_page(self._page_index - 1))
        root.bind("<Control-Next>", lambda _e: self._go_to_page(self._page_index + 1))

    def _bring_to_front(self) -> None:
        try:
            self.root.lift()
            self.root.attributes("-topmost", True)
            self.root.after(300, self._clear_topmost)
            self.root.focus_force()
        except self.tk.TclError:
            pass

    def _clear_topmost(self) -> None:
        try:
            self.root.attributes("-topmost", False)
        except self.tk.TclError:
            pass

    # -- ciclo de vida ------------------------------------------------------

    def close(self) -> None:
        """Fecha a janela; o laço termina e a thread libera o documento."""
        self.destroy_root()

    def destroy_root(self) -> None:
        try:
            self.root.destroy()
        except self.tk.TclError:
            pass

    def release(self) -> None:
        """Libera imagem e documento (idempotente). Deve rodar na thread da janela."""
        if self._released:
            return
        self._released = True
        document = self._document
        self._document = None
        self._photo = None
        self._image_size = (0, 0)
        with _PDFIUM_LOCK:
            _safe_close(document)
        with _OPEN_TK_LOCK:
            _OPEN_TK_VIEWERS.discard(self)

    # -- renderização -------------------------------------------------------

    def _to_photo(self, pil_image):
        buffer = io.BytesIO()
        pil_image.save(buffer, format="PNG", compress_level=1)
        data = base64.b64encode(buffer.getvalue()).decode("ascii")
        return self.tk.PhotoImage(master=self.root, data=data)

    def _show_image(self, pil_image) -> None:
        photo = self._to_photo(pil_image)
        self.canvas.itemconfigure(self._image_item, image=photo)
        self._photo = photo  # a referência impede a coleta da imagem pelo Tk
        self._image_size = pil_image.size
        self._layout()

    def _clear_image(self) -> None:
        self.canvas.itemconfigure(self._image_item, image="")
        self._photo = None
        self._image_size = (0, 0)
        self._layout()

    def _layout(self) -> None:
        canvas_width = max(self.canvas.winfo_width(), 1)
        image_width, image_height = self._image_size
        self.canvas.coords(self._image_item, max((canvas_width - image_width) // 2, 0), 0)
        self.canvas.configure(scrollregion=(0, 0, max(image_width, canvas_width), max(image_height, 1)))

    def _set_message(self, text: Optional[str]) -> None:
        if text:
            self.message_label.configure(text=text)
            self.message_label.pack(side="top", fill="x", padx=6, pady=4, before=self.body)
        else:
            self.message_label.pack_forget()

    def _render(self) -> None:
        if self._document is None:
            return
        try:
            image, zoom = _render_page_image(self._document, self._page_index, self._zoom)
            self._zoom = zoom
            self._show_image(image)
            self._set_message(None)
        except Exception:
            LOG.exception("Falha ao renderizar a página %d de %s", self._page_index + 1, self.path)
            self._clear_image()
            self._set_message(f"Não foi possível exibir a página {self._page_index + 1}.")
            _notify(
                self._notify_callback,
                "Não foi possível exibir a página",
                f"{self.path.name}: página {self._page_index + 1}",
            )
        self._sync_controls()

    def _sync_controls(self) -> None:
        self.page_label.configure(text=f"Página {self._page_index + 1} de {self._page_count}")
        self.prev_button.state(["!disabled"] if self._page_index > 0 else ["disabled"])
        self.next_button.state(["!disabled"] if self._page_index < self._page_count - 1 else ["disabled"])
        self.zoom_label.configure(text=f"{round(self._zoom * 100)}%")

    # -- navegação e zoom ---------------------------------------------------

    def _go_to_page(self, index: int) -> None:
        index = max(0, min(index, self._page_count - 1))
        if index == self._page_index:
            return
        self._page_index = index
        self._render()
        self.canvas.yview_moveto(0)

    def _set_zoom(self, zoom: float) -> None:
        zoom = min(max(zoom, ZOOM_MIN), ZOOM_MAX)
        if abs(zoom - self._zoom) < 1e-3:
            return
        fraction = self.canvas.yview()[0]
        self._zoom = zoom
        self._render()
        self.root.update_idletasks()
        self.canvas.yview_moveto(fraction)

    def _zoom_step(self, direction: int) -> None:
        if direction > 0:
            larger = [step for step in ZOOM_STEPS if step > self._zoom + 1e-3]
            self._set_zoom(larger[0] if larger else ZOOM_MAX)
        else:
            smaller = [step for step in ZOOM_STEPS if step < self._zoom - 1e-3]
            self._set_zoom(smaller[-1] if smaller else ZOOM_MIN)

    def _fit_width(self) -> None:
        if self._document is None:
            return
        page = None
        try:
            with _PDFIUM_LOCK:
                page = self._document[self._page_index]
                width_pt, _height_pt = page.get_size()
        except Exception:
            LOG.exception("Falha ao medir a página %d", self._page_index + 1)
            return
        finally:
            if page is not None:
                with _PDFIUM_LOCK:
                    _safe_close(page)
        available = self.canvas.winfo_width() - FIT_MARGIN_PX
        if available <= 0 or width_pt <= 0:
            return
        self._set_zoom(available / (width_pt * BASE_SCALE))

    # -- eventos ------------------------------------------------------------

    def _on_wheel(self, event):
        delta = event.delta
        if not delta:
            return None
        if event.state & 0x0004:  # Ctrl: zoom
            self._zoom_step(1 if delta > 0 else -1)
            return "break"
        steps = max(1, abs(delta) // 120) * (-1 if delta > 0 else 1)
        if event.state & 0x0001:  # Shift: rolagem horizontal
            self.canvas.xview_scroll(steps, "units")
        else:
            self.canvas.yview_scroll(steps, "units")
        return "break"


def _tk_thread_main(tk, ttk, path: Path, document, first_image, first_zoom: float,
                    notify: Optional[NotifyCallback], startup: _TkStartup) -> None:
    """Thread da janela Tkinter: cria a janela, sinaliza a thread chamadora e roda o laço."""
    viewer: Optional[_TkPdfViewer] = None
    try:
        viewer = _TkPdfViewer(tk, ttk, path, document, first_image, first_zoom, notify)
        with _OPEN_TK_LOCK:
            _OPEN_TK_VIEWERS.add(viewer)
        if startup.cancelled.is_set():  # a thread chamadora desistiu por tempo limite
            viewer.destroy_root()
            viewer.release()
            return
    except BaseException as exc:
        startup.error = exc
        if viewer is not None:
            viewer.destroy_root()
            viewer.release()
        else:
            with _PDFIUM_LOCK:
                _safe_close(document)
        startup.ready.set()
        return
    startup.ready.set()
    try:
        viewer.root.mainloop()
    except Exception:
        LOG.exception("Falha no laço do visualizador embutido (Tkinter)")
    finally:
        viewer.destroy_root()
        viewer.release()


def _open_pdf_windows(pdf_path: Path, notify: Optional[NotifyCallback]) -> None:
    """Abre o PDF em uma janela Tkinter (thread própria). Propaga erros de inicialização."""
    try:
        import tkinter as tk
        from tkinter import ttk
    except ImportError as exc:
        raise RuntimeError("O visualizador embutido requer o Tkinter.") from exc
    try:
        import pypdfium2 as pdfium  # importação sob demanda
    except ImportError as exc:
        raise ImportError("O visualizador embutido requer o pacote pypdfium2.") from exc

    with _PDFIUM_LOCK:
        document = pdfium.PdfDocument(str(pdf_path))
    try:
        with _PDFIUM_LOCK:
            page_count = len(document)
        if page_count == 0:
            raise ValueError(f"O PDF não tem páginas: {pdf_path.name}")
        first_image, first_zoom = _render_page_image(document, 0, 1.0)
    except Exception:
        with _PDFIUM_LOCK:
            _safe_close(document)
        raise

    startup = _TkStartup()
    thread = threading.Thread(
        target=_tk_thread_main,
        args=(tk, ttk, pdf_path, document, first_image, first_zoom, notify, startup),
        name="posvirtual-pdf-viewer",
        daemon=True,
    )
    try:
        thread.start()
    except Exception:
        with _PDFIUM_LOCK:
            _safe_close(document)
        raise
    # A thread da janela passa a ser dona do documento a partir daqui.
    if not startup.ready.wait(TK_STARTUP_TIMEOUT_SECONDS):
        startup.cancelled.set()
        raise RuntimeError("Tempo limite ao iniciar o visualizador embutido (Tkinter).")
    if startup.error is not None:
        raise RuntimeError(
            f"Não foi possível iniciar o visualizador embutido (Tkinter): {startup.error}"
        ) from startup.error


def open_pdf(path, notify: Optional[NotifyCallback] = None) -> None:
    """Abre ``path`` em uma janela com navegação por páginas e zoom.

    Linux: janela GTK não modal; a função retorna sem iniciar um laço GTK próprio
    e deve ser chamada a partir de um laço GTK em execução (como o da bandeja).

    Windows: janela Tkinter em thread própria; a função não bloqueia a bandeja e
    retorna depois que a janela foi criada e a primeira página foi renderizada.

    Levanta exceção se o documento não puder ser exibido: ImportError se o
    pypdfium2 não estiver instalado, RuntimeError se o GTK/Tkinter ou a sessão
    gráfica faltarem, FileNotFoundError, ValueError ou erros do pypdfium2 para
    arquivos inválidos. O chamador decide o fallback. ``notify(título, corpo)`` é
    usado apenas para problemas posteriores, quando a janela já está visível.
    """
    pdf_path = Path(path).expanduser()
    if not pdf_path.is_file():
        raise FileNotFoundError(f"PDF não encontrado: {pdf_path}")

    if os.name == "nt":
        _open_pdf_windows(pdf_path, notify)
        return

    import pypdfium2 as pdfium  # importação sob demanda: pode levantar ImportError

    toolkit = _load_gtk()
    document = pdfium.PdfDocument(str(pdf_path))
    try:
        if len(document) == 0:
            raise ValueError(f"O PDF não tem páginas: {pdf_path.name}")
        viewer = _PdfViewer(pdf_path, document, toolkit, notify)
    except Exception:
        _safe_close(document)
        raise

    _OPEN_VIEWERS.add(viewer)
    try:
        viewer.render(strict=True)
    except Exception:
        viewer.close()  # libera a janela e o documento antes de propagar
        raise
    viewer.show()
