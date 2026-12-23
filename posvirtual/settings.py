"""Configurações do POSvirtual (Linux e Windows): preferência do visualizador de PDF e informações da impressora.

A preferência é gravada em JSON no perfil do usuário e relida a cada consulta,
de modo que uma mudança vale na próxima abertura de PDF, sem reiniciar a bandeja:

- Linux: ``$XDG_CONFIG_HOME/taskblu/posvirtual.json`` (padrão ``~/.config/taskblu``).
- Windows: ``%APPDATA%/Taskblu/POSvirtual/posvirtual.json``.

Uso pela bandeja::

    from .settings import get_viewer_preference, open_settings

    if get_viewer_preference() == "embedded":
        ...                                   # visualizador embutido
    open_settings(notify=self._notify)        # tela de configurações

No Linux a tela é GTK 3 e mostra também o estado da fila CUPS (``lpstat``). No
Windows a tela é Tkinter, roda em thread própria (sem bloquear a bandeja) e não
consulta filas de impressão: esta edição não instala uma fila do Windows. GTK,
Tkinter e ``lpstat`` são opcionais: a ausência de qualquer um deles é tratada
sem levantar exceção para a bandeja.
"""
from __future__ import annotations

import json
import logging
import os
import subprocess
import tempfile
import threading
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Optional

LOG = logging.getLogger("posvirtual.settings")

__all__ = [
    "VIEWER_EMBEDDED",
    "VIEWER_SYSTEM",
    "DEFAULT_VIEWER",
    "DEFAULT_CUPS_QUEUE",
    "CupsQueueStatus",
    "get_viewer_preference",
    "set_viewer_preference",
    "settings_path",
    "tcp_address_text",
    "query_cups_queue",
    "open_settings",
]

NotifyCallback = Callable[[str, str], None]

VIEWER_EMBEDDED = "embedded"
VIEWER_SYSTEM = "system"
VIEWER_CHOICES = (VIEWER_EMBEDDED, VIEWER_SYSTEM)
DEFAULT_VIEWER = VIEWER_EMBEDDED

SETTINGS_KEY = "pdf_viewer"
SETTINGS_FILENAME = "posvirtual.json"

DEFAULT_TCP_HOST = "127.0.0.1"
DEFAULT_TCP_PORT = 9100
# Nome padrão da fila criada por scripts/install-cups.sh.
DEFAULT_CUPS_QUEUE = "POStech_Virtual"
LPSTAT_TIMEOUT_SECONDS = 5.0

# Aviso exibido na tela do Windows: não há fila de impressão do Windows para consultar.
WINDOWS_PRINTER_NOTICE = (
    "Esta edição do POSvirtual não instala uma fila de impressão do Windows. "
    "Configure o sistema emissor como impressora de rede ESC/POS usando o endereço TCP acima."
)
TK_SETTINGS_STARTUP_TIMEOUT_SECONDS = 10.0


# ---------------------------------------------------------------------------
# Persistência da preferência
# ---------------------------------------------------------------------------

def config_dir() -> Path:
    """Diretório de configuração do usuário (XDG no Linux; %APPDATA% no Windows)."""
    if os.name == "nt":
        appdata = os.environ.get("APPDATA", "")
        # Valor ausente ou relativo é ignorado: usa o local padrão do perfil do usuário.
        root = Path(appdata) if appdata and os.path.isabs(appdata) else Path.home() / "AppData" / "Roaming"
        return root / "Taskblu" / "POSvirtual"
    base = os.environ.get("XDG_CONFIG_HOME", "")
    # Pela especificação XDG, valores não absolutos devem ser ignorados.
    root = Path(base) if base and os.path.isabs(base) else Path.home() / ".config"
    return root / "taskblu"


def settings_path() -> Path:
    return config_dir() / SETTINGS_FILENAME


def _read_settings(path: Path) -> dict[str, Any]:
    try:
        text = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return {}
    except (OSError, UnicodeError):
        LOG.warning("Não foi possível ler as configurações em %s", path, exc_info=True)
        return {}
    try:
        data = json.loads(text)
    except json.JSONDecodeError:
        LOG.warning("Configurações inválidas (JSON) em %s; usando o padrão", path)
        return {}
    if not isinstance(data, dict):
        LOG.warning("Configurações inválidas em %s: esperado um objeto JSON", path)
        return {}
    return data


def _write_json_atomic(path: Path, data: dict[str, Any]) -> None:
    """Grava o JSON em arquivo temporário no mesmo diretório e o renomeia sobre o destino."""
    directory = path.parent
    directory.mkdir(parents=True, exist_ok=True, mode=0o700)
    fd, tmp_name = tempfile.mkstemp(prefix=f"{path.name}.", suffix=".tmp", dir=directory)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(data, handle, ensure_ascii=False, indent=2, sort_keys=True)
            handle.write("\n")
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_name, path)
    except BaseException:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise
    try:  # melhor esforço: persiste a renomeação no diretório
        dir_fd = os.open(directory, os.O_RDONLY)
        try:
            os.fsync(dir_fd)
        finally:
            os.close(dir_fd)
    except OSError:
        pass


def get_viewer_preference() -> str:
    """Devolve ``"embedded"`` ou ``"system"``, relendo o arquivo a cada chamada.

    Nunca levanta exceção: qualquer problema de leitura resulta no padrão (``embedded``).
    """
    try:
        value = _read_settings(settings_path()).get(SETTINGS_KEY)
    except Exception:
        LOG.warning("Falha ao consultar a preferência do visualizador", exc_info=True)
        return DEFAULT_VIEWER
    return value if value in VIEWER_CHOICES else DEFAULT_VIEWER


def set_viewer_preference(value: str) -> None:
    """Grava a preferência. Levanta ValueError (valor inválido) ou OSError (falha de gravação)."""
    if value not in VIEWER_CHOICES:
        raise ValueError(f"Visualizador inválido: {value!r}")
    path = settings_path()
    data = _read_settings(path)  # preserva outras chaves existentes
    data[SETTINGS_KEY] = value
    _write_json_atomic(path, data)


# ---------------------------------------------------------------------------
# Endereço TCP e fila CUPS (somente leitura)
# ---------------------------------------------------------------------------

def tcp_address() -> tuple[str, int]:
    """Endereço TCP do servidor ESC/POS (POSVIRTUAL_HOST/POSVIRTUAL_PORT; padrão 127.0.0.1:9100)."""
    host = os.environ.get("POSVIRTUAL_HOST", "").strip() or DEFAULT_TCP_HOST
    raw_port = os.environ.get("POSVIRTUAL_PORT", "").strip()
    try:
        port = int(raw_port) if raw_port else DEFAULT_TCP_PORT
        if not 0 < port < 65536:
            raise ValueError(raw_port)
    except ValueError:
        port = DEFAULT_TCP_PORT
    return host, port


def tcp_address_text() -> str:
    host, port = tcp_address()
    return f"[{host}]:{port}" if ":" in host else f"{host}:{port}"


@dataclass(frozen=True)
class CupsQueueStatus:
    """Resultado da consulta ao lpstat.

    ``state``: ``installed`` (fila encontrada), ``not_installed`` (o CUPS
    respondeu que a fila não existe) ou ``unavailable`` (não foi possível consultar).
    """

    state: str
    queue: str = DEFAULT_CUPS_QUEUE
    name: Optional[str] = None  # nome real, lido da saída do lpstat
    detail: str = ""


def _parse_lpstat_printer(output: str, queue: str) -> Optional[tuple[str, str]]:
    """Extrai (nome real, descrição do estado) de linhas ``printer NOME is idle. ...``."""
    found: Optional[tuple[str, str]] = None
    for line in output.splitlines():
        parts = line.strip().split(None, 2)
        if len(parts) < 2 or parts[0] != "printer":
            continue
        name = parts[1]
        rest = parts[2].lower() if len(parts) > 2 else ""
        if "disabled" in rest:
            state = "desabilitada"
        elif "now printing" in rest:
            state = "imprimindo"
        elif "idle" in rest:
            state = "ociosa (pronta)"
        else:
            state = parts[2].strip() if len(parts) > 2 else "estado desconhecido"
        if name == queue:
            return name, state
        if found is None:
            found = (name, state)
    return found


def query_cups_queue(queue: str = DEFAULT_CUPS_QUEUE, timeout: float = LPSTAT_TIMEOUT_SECONDS) -> CupsQueueStatus:
    """Consulta a fila com ``lpstat -p`` (somente leitura). Nunca levanta exceção."""
    env = dict(os.environ)
    env["LC_ALL"] = "C"  # saída estável para a análise do texto
    env["LANG"] = "C"
    env.pop("LANGUAGE", None)
    try:
        result = subprocess.run(
            ["lpstat", "-p", queue],
            capture_output=True,
            text=True,
            timeout=timeout,
            env=env,
            check=False,
        )
    except FileNotFoundError:
        return CupsQueueStatus("unavailable", queue, detail="o comando lpstat não foi encontrado (pacote cups-client).")
    except subprocess.TimeoutExpired:
        return CupsQueueStatus("unavailable", queue, detail="a consulta ao lpstat excedeu o tempo limite.")
    except Exception as exc:
        LOG.warning("Falha ao executar o lpstat", exc_info=True)
        return CupsQueueStatus("unavailable", queue, detail=f"não foi possível executar o lpstat: {exc}")

    stdout = (result.stdout or "").strip()
    stderr = (result.stderr or "").strip()
    if result.returncode == 0:
        parsed = _parse_lpstat_printer(stdout, queue)
        if parsed is None:
            return CupsQueueStatus("unavailable", queue, detail="resposta inesperada do lpstat.")
        name, state = parsed
        return CupsQueueStatus("installed", queue, name=name, detail=state)

    lowered = stderr.lower()
    if any(marker in lowered for marker in ("invalid destination", "unknown destination", "unknown printer", "does not exist")):
        return CupsQueueStatus("not_installed", queue)
    return CupsQueueStatus(
        "unavailable", queue, detail=stderr or f"o lpstat terminou com o código {result.returncode}."
    )


def describe_cups_status(status: CupsQueueStatus) -> str:
    """Texto em português para a tela de configurações."""
    if status.state == "installed":
        return f"Fila CUPS «{status.name}» instalada — {status.detail}."
    if status.state == "not_installed":
        return (
            f"Impressora virtual não instalada: a fila CUPS «{status.queue}» não foi encontrada. "
            "Para criá-la, use scripts/install-cups.sh. Filas criadas com outro nome não são detectadas aqui."
        )
    return f"Não foi possível consultar a fila CUPS «{status.queue}»: {status.detail}"


# ---------------------------------------------------------------------------
# Tela GTK 3 (Linux)
# ---------------------------------------------------------------------------

_NO_NOTIFY_MESSAGE = "%s — %s"
_SETTINGS_WINDOW: Optional["_SettingsWindow"] = None


def _notify(notify: Optional[NotifyCallback], title: str, body: str) -> None:
    if notify is None:
        LOG.warning(_NO_NOTIFY_MESSAGE, title, body)
        return
    try:
        notify(title, body)
    except Exception:  # o callback é externo; nunca deve derrubar o agente
        LOG.exception("Falha ao enviar a notificação: %s", title)


def _load_gtk():
    """Devolve (Gtk, GLib) ou levanta RuntimeError."""
    try:
        import gi

        gi.require_version("Gtk", "3.0")
        from gi.repository import Gdk, GLib, Gtk
    except (ImportError, ValueError) as exc:
        raise RuntimeError("A tela de configurações requer python3-gi e o GTK 3.") from exc
    if Gdk.Display.get_default() is None:
        raise RuntimeError("Não há sessão gráfica disponível para a tela de configurações.")
    return Gtk, GLib


class _SettingsWindow:
    def __init__(self, toolkit, notify: Optional[NotifyCallback]):
        self.Gtk, self.GLib = toolkit
        self._notify_callback = notify
        self._closed = False
        self._build_ui()
        self._refresh_cups()

    def _label(self, text: str = "", markup: bool = False):
        label = self.Gtk.Label()
        if markup:
            label.set_markup(text)
        else:
            label.set_text(text)
        label.set_xalign(0)
        label.set_line_wrap(True)
        label.set_max_width_chars(70)
        return label

    def _build_ui(self) -> None:
        Gtk = self.Gtk
        self.window = Gtk.Window(title="Configurações — POSvirtual")
        self.window.set_default_size(560, -1)
        self.window.set_resizable(True)

        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8)
        box.set_border_width(14)

        box.pack_start(self._label("<b>Visualizador de PDF</b>", markup=True), False, False, 0)
        preference = get_viewer_preference()
        self.embedded_radio = Gtk.RadioButton.new_with_label_from_widget(
            None, "Visualizador embutido (padrão)"
        )
        self.system_radio = Gtk.RadioButton.new_with_label_from_widget(
            self.embedded_radio, "Visualizador de PDF do sistema operacional"
        )
        (self.system_radio if preference == VIEWER_SYSTEM else self.embedded_radio).set_active(True)
        box.pack_start(self.embedded_radio, False, False, 0)
        box.pack_start(self.system_radio, False, False, 0)
        box.pack_start(
            self._label("A escolha vale a partir da próxima abertura de PDF; não é preciso reiniciar."),
            False, False, 0,
        )

        self.status_label = self._label()
        box.pack_start(self.status_label, False, False, 0)

        buttons = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
        save_button = Gtk.Button(label="Salvar")
        save_button.connect("clicked", self._on_save)
        close_button = Gtk.Button(label="Fechar")
        close_button.connect("clicked", lambda _b: self.window.destroy())
        buttons.pack_end(close_button, False, False, 0)
        buttons.pack_end(save_button, False, False, 0)
        box.pack_start(buttons, False, False, 0)

        box.pack_start(Gtk.Separator(orientation=Gtk.Orientation.HORIZONTAL), False, False, 4)

        box.pack_start(self._label("<b>Impressora virtual</b>", markup=True), False, False, 0)
        tcp_label = self._label(
            f"Endereço TCP do servidor ESC/POS: {tcp_address_text()} "
            "(POSVIRTUAL_HOST / POSVIRTUAL_PORT; padrão 127.0.0.1:9100)."
        )
        tcp_label.set_selectable(True)
        box.pack_start(tcp_label, False, False, 0)
        self.cups_label = self._label()
        self.cups_label.set_selectable(True)
        box.pack_start(self.cups_label, False, False, 0)
        self.refresh_button = Gtk.Button(label="Atualizar estado da fila")
        self.refresh_button.connect("clicked", lambda _b: self._refresh_cups())
        refresh_box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL)
        refresh_box.pack_start(self.refresh_button, False, False, 0)
        box.pack_start(refresh_box, False, False, 0)

        self.window.add(box)
        self.window.connect("destroy", self._on_destroy)
        self.window.connect("key-press-event", self._on_key)

    def show(self) -> None:
        self.window.show_all()
        self.window.present()

    def present(self) -> None:
        self.window.present()

    # -- ações --------------------------------------------------------------

    def _on_save(self, _button) -> None:
        choice = VIEWER_SYSTEM if self.system_radio.get_active() else VIEWER_EMBEDDED
        try:
            set_viewer_preference(choice)
        except (OSError, ValueError) as exc:
            LOG.exception("Não foi possível salvar as configurações")
            self.status_label.set_text(f"Não foi possível salvar a preferência: {exc}")
            _notify(self._notify_callback, "Configurações não salvas", str(exc))
            return
        nome = "embutido" if choice == VIEWER_EMBEDDED else "do sistema operacional"
        self.status_label.set_text(f"Preferência salva: visualizador {nome}.")

    def _refresh_cups(self) -> None:
        self.cups_label.set_text("Consultando a fila CUPS…")
        self.refresh_button.set_sensitive(False)

        def worker() -> None:
            try:
                status = query_cups_queue()
            except Exception as exc:  # query_cups_queue não deveria levantar; defesa extra
                LOG.exception("Falha ao consultar a fila CUPS")
                status = CupsQueueStatus("unavailable", detail=str(exc))
            self.GLib.idle_add(self._apply_cups_status, status)

        threading.Thread(target=worker, name="posvirtual-lpstat", daemon=True).start()

    def _apply_cups_status(self, status: CupsQueueStatus) -> bool:
        if not self._closed:
            self.cups_label.set_text(describe_cups_status(status))
            self.refresh_button.set_sensitive(True)
        return False

    def _on_key(self, _widget, event) -> bool:
        from gi.repository import Gdk

        if event.keyval == Gdk.KEY_Escape:
            self.window.destroy()
            return True
        return False

    def _on_destroy(self, _widget) -> None:
        global _SETTINGS_WINDOW
        self._closed = True
        if _SETTINGS_WINDOW is self:
            _SETTINGS_WINDOW = None


# ---------------------------------------------------------------------------
# Tela Tkinter (Windows)
# ---------------------------------------------------------------------------

_WIN_SETTINGS_LOCK = threading.Lock()
_WIN_SETTINGS_THREAD: Optional[threading.Thread] = None
# Sinaliza à thread da janela que ela deve vir para a frente (Tk não é thread-safe).
_WIN_PRESENT = threading.Event()


class _TkSettingsStartup:
    """Sincroniza a thread chamadora com a thread da janela Tkinter."""

    def __init__(self) -> None:
        self.ready = threading.Event()
        self.cancelled = threading.Event()
        self.error: Optional[BaseException] = None


class _TkSettingsWindow:
    """Tela de configurações em Tkinter. Usada apenas na thread da janela."""

    def __init__(self, tk, ttk, notify: Optional[NotifyCallback]):
        self.tk = tk
        self.ttk = ttk
        self._notify_callback = notify
        self.root = tk.Tk()  # TclError se não houver sessão gráfica
        try:
            self._build_ui()
            self._bring_to_front()
            _WIN_PRESENT.clear()
            self.root.after(250, self._poll_present)
        except BaseException:
            self.destroy()
            raise

    def _build_ui(self) -> None:
        tk, ttk = self.tk, self.ttk
        root = self.root
        root.title("Configurações — POSvirtual")
        root.minsize(480, 320)
        root.protocol("WM_DELETE_WINDOW", self.destroy)
        root.bind("<Escape>", lambda _e: self.destroy())

        wrap = 520
        frame = ttk.Frame(root, padding=14)
        frame.pack(fill="both", expand=True)

        ttk.Label(frame, text="Visualizador de PDF", font=("Segoe UI", 10, "bold")).pack(anchor="w")
        # A preferência é relida a cada abertura da tela.
        self.choice = tk.StringVar(master=root, value=get_viewer_preference())
        ttk.Radiobutton(
            frame, text="Visualizador embutido (padrão)", value=VIEWER_EMBEDDED, variable=self.choice
        ).pack(anchor="w", pady=(6, 0))
        ttk.Radiobutton(
            frame, text="Visualizador de PDF do sistema operacional", value=VIEWER_SYSTEM, variable=self.choice
        ).pack(anchor="w")
        ttk.Label(
            frame,
            text="A escolha vale a partir da próxima abertura de PDF; não é preciso reiniciar.",
            wraplength=wrap, justify="left",
        ).pack(anchor="w", pady=(6, 0))

        self.status_label = ttk.Label(frame, text="", wraplength=wrap, justify="left")
        self.status_label.pack(anchor="w", pady=(6, 0))

        buttons = ttk.Frame(frame)
        buttons.pack(fill="x", pady=(8, 0))
        ttk.Button(buttons, text="Fechar", command=self.destroy).pack(side="right")
        ttk.Button(buttons, text="Salvar", command=self._on_save).pack(side="right", padx=(0, 6))

        ttk.Separator(frame, orient="horizontal").pack(fill="x", pady=12)

        ttk.Label(frame, text="Impressora virtual", font=("Segoe UI", 10, "bold")).pack(anchor="w")
        ttk.Label(
            frame,
            text="Endereço TCP do servidor ESC/POS (POSVIRTUAL_HOST / POSVIRTUAL_PORT; padrão 127.0.0.1:9100):",
            wraplength=wrap, justify="left",
        ).pack(anchor="w", pady=(6, 2))
        address = ttk.Entry(frame)
        address.insert(0, tcp_address_text())
        address.state(["readonly"])
        address.pack(fill="x")
        ttk.Label(frame, text=WINDOWS_PRINTER_NOTICE, wraplength=wrap, justify="left").pack(
            anchor="w", pady=(8, 0)
        )

    def _on_save(self) -> None:
        choice = self.choice.get()
        try:
            set_viewer_preference(choice)
        except (OSError, ValueError) as exc:
            LOG.exception("Não foi possível salvar as configurações")
            self.status_label.configure(text=f"Não foi possível salvar a preferência: {exc}")
            _notify(self._notify_callback, "Configurações não salvas", str(exc))
            return
        nome = "embutido" if choice == VIEWER_EMBEDDED else "do sistema operacional"
        self.status_label.configure(text=f"Preferência salva: visualizador {nome}.")

    def _bring_to_front(self) -> None:
        try:
            self.root.deiconify()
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

    def _poll_present(self) -> None:
        if _WIN_PRESENT.is_set():
            _WIN_PRESENT.clear()
            self._bring_to_front()
        try:
            self.root.after(250, self._poll_present)
        except self.tk.TclError:
            pass

    def destroy(self) -> None:
        try:
            self.root.destroy()
        except self.tk.TclError:
            pass


def _tk_settings_main(tk, ttk, notify: Optional[NotifyCallback], startup: _TkSettingsStartup) -> None:
    """Thread da janela: cria a tela, sinaliza a thread chamadora e roda o laço do Tk."""
    window: Optional[_TkSettingsWindow] = None
    try:
        window = _TkSettingsWindow(tk, ttk, notify)
        if startup.cancelled.is_set():  # a thread chamadora desistiu por tempo limite
            window.destroy()
            return
    except BaseException as exc:
        startup.error = exc
        startup.ready.set()
        return
    startup.ready.set()
    try:
        window.root.mainloop()
    except Exception:
        LOG.exception("Falha no laço da tela de configurações (Tkinter)")
    finally:
        window.destroy()


def _open_settings_windows(notify: Optional[NotifyCallback]) -> bool:
    """Abre (ou traz à frente) a tela Tkinter em thread própria. Propaga erros de inicialização."""
    global _WIN_SETTINGS_THREAD
    try:
        import tkinter as tk
        from tkinter import ttk
    except ImportError as exc:
        raise RuntimeError("A tela de configurações requer o Tkinter.") from exc

    with _WIN_SETTINGS_LOCK:
        thread = _WIN_SETTINGS_THREAD
        if thread is not None and thread.is_alive():
            _WIN_PRESENT.set()  # a thread da janela a traz para a frente
            return True
        startup = _TkSettingsStartup()
        thread = threading.Thread(
            target=_tk_settings_main,
            args=(tk, ttk, notify, startup),
            name="posvirtual-settings",
            daemon=True,
        )
        _WIN_SETTINGS_THREAD = thread
        thread.start()

    if not startup.ready.wait(TK_SETTINGS_STARTUP_TIMEOUT_SECONDS):
        startup.cancelled.set()
        raise RuntimeError("Tempo limite ao abrir a tela de configurações (Tkinter).")
    if startup.error is not None:
        raise RuntimeError(
            f"Não foi possível abrir a tela de configurações (Tkinter): {startup.error}"
        ) from startup.error
    return True


def open_settings(notify: Optional[NotifyCallback] = None) -> bool:
    """Abre (ou traz à frente) a tela de configurações; devolve True se ela está visível.

    Linux: tela GTK 3, a ser chamada a partir do laço GTK da bandeja.
    Windows: tela Tkinter em thread própria; a chamada não bloqueia a bandeja.

    Nunca levanta exceção: se o GTK/Tkinter ou a sessão gráfica estiverem
    indisponíveis, registra o erro no log e avisa o usuário por
    ``notify(título, corpo)``.
    """
    global _SETTINGS_WINDOW
    try:
        if os.name == "nt":
            return _open_settings_windows(notify)
        if _SETTINGS_WINDOW is not None:
            _SETTINGS_WINDOW.present()
            return True
        toolkit = _load_gtk()
        window = _SettingsWindow(toolkit, notify)
        _SETTINGS_WINDOW = window
        window.show()
        return True
    except Exception as exc:
        LOG.exception("Não foi possível abrir a tela de configurações")
        _SETTINGS_WINDOW = None
        _notify(notify, "Configurações indisponíveis", str(exc))
        return False
