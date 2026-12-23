# MELHORIAS — POSvirtual

Este documento lista propostas priorizadas e não altera código. As observações vêm de README.md, scripts/install-cups.sh, debian/control, requirements.txt, packaging/windows/requirements.txt, posvirtual/tray_agent.py e posvirtual/win_tray.py.

**Escala de esforço (estimativa):**
- **P:** até 1 dia.
- **M:** 2 a 4 dias.
- **G:** 1 a 2 semanas.

**Fora do escopo:** porta, fila CUPS e diretório de saída permanecem como estão. Não são tratados como melhorias, nem editados, nem tornados configuráveis.

## 1. Compatibilidade de licenças e empacotamento do visualizador

- **Prioridade:** 1 (pré-requisito das propostas 2 e 3).
- **Problema observado:**
  - Não há dependência de renderização de PDF em `requirements.txt` (Pillow, qrcode, reportlab), em `packaging/windows/requirements.txt` (pystray, pyinstaller) nem em `debian/control`.
  - O pacote Debian é `Architecture: all`.
  - O README declara o produto como propriedade da Taskblu, com avisos de terceiros em COPYRIGHT.md.
- **Proposta:**
  - Só considerar dependências com licença compatível com software proprietário. Bibliotecas AGPL ou GPL estão excluídas.
  - Verificar na fonte oficial a licença da candidata e de todas as dependências transitivas. Descartar opções cuja licença não possa ser confirmada.
  - Avaliar o impacto no pacote Debian (binários nativos versus `Architecture: all`) e no build PyInstaller usado pelo instalador Windows.
  - Documentar a decisão junto aos avisos de terceiros.
- **Benefício:** evita risco jurídico e falhas de instalação antes de investir na implementação.
- **Esforço:** P a M (~1–2 dias para avaliar e testar uma alternativa compatível nas duas plataformas).

## 2. Visualizador de PDF embutido

- **Prioridade:** 1.
- **Problema observado:**
  - No Linux, `TrayAgent._open_pdf` abre o PDF no visualizador padrão via `Gio.AppInfo.launch_default_for_uri`.
  - No Windows, `WindowsTrayAgent._open_pdf` usa `os.startfile`.
  - Não existe visualizador embutido.
- **Proposta:**
  - Visualizador embutido acionado pela bandeja, em "Abrir PDF mais recente" e nos itens de "Histórico de PDFs".
  - Recursos:
    - navegação entre páginas;
    - zoom;
    - suporte a cupons altos (o README cita até 20 mil px por cupom).
  - Respeitar a escolha feita na tela de configuração (proposta 3).
  - Se o visualizador embutido ou a sua dependência não estiver disponível, abrir o visualizador do sistema e avisar o usuário pelas notificações existentes (`notify-send` no Linux, `icon.notify` no Windows).
  - Linux primeiro, depois Windows.
- **Benefício:** o usuário confere o cupom na hora, sem depender de um leitor externo. Com o fallback, o PDF sempre abre.
- **Esforço:** G (~1,5 semana somando Linux e Windows).

## 3. Tela de configuração com escolha do visualizador

- **Prioridade:** 1.
- **Problema observado:**
  - Os menus (`TrayAgent.__init__` e `WindowsTrayAgent._menu`) oferecem apenas Abrir PDF mais recente, Histórico, Sobre, Suporte e Encerrar; no Windows, também Iniciar/Parar servidor.
  - Não há tela de configuração nem preferência persistida; `tray_agent.main` aceita `--output` e `--version`, e nenhuma das duas opções define preferências do usuário.
- **Proposta:**
  - Item "Configurações…" na bandeja, com a escolha entre **visualizador embutido (padrão)** e **visualizador de PDF do sistema operacional**.
  - Preferência salva no perfil do usuário e aplicada sem reiniciar: vale na próxima abertura, do "mais recente" ou do histórico.
  - A tela também exibe, só para leitura, o estado da impressora virtual (proposta 4).
- **Benefício:** a escolha fica fácil de encontrar, vale na hora e persiste entre sessões.
- **Esforço:** M (~2–3 dias para as duas plataformas, incluindo a persistência).

## 4. Informação do nome da fila CUPS

- **Prioridade:** 2.
- **Problema observado:**
  - `scripts/install-cups.sh` define `POStech_Virtual` como nome padrão da fila (`QUEUE="${1:-POStech_Virtual}"`), e esse nome pode ser sobrescrito pelo argumento do script. O README usa o mesmo nome no Modo 2.
  - A bandeja não mostra nome de impressora; o título do ícone é apenas "POSvirtual — Taskblu".
  - O README documenta dois caminhos independentes: a fila CUPS e o servidor ESC/POS por TCP. O endereço TCP padrão documentado é `127.0.0.1:9100`.
- **Proposta:**
  - Exibir na tela de configuração, apenas como informação, o endereço local do servidor ESC/POS (`127.0.0.1:9100`), identificado como tal. Ele **não** é a fila CUPS e não deve ser apresentado como se fosse.
  - Consultar `lpstat` (somente leitura) para verificar a fila:
    - se a fila for encontrada, exibir o nome detectado (o padrão é `POStech_Virtual`, mas a instalação pode ter usado outro);
    - se não for encontrada, exibir explicitamente "Impressora virtual não instalada", sem apresentar o nome padrão como uma fila detectada.
  - Sem edição nem reconfiguração da fila.
  - No Windows o item da fila não se aplica, porque o README informa que a integração CUPS é só para Ubuntu.
- **Benefício:** o usuário sabe qual impressora selecionar no diálogo de impressão, distingue o padrão de uma fila personalizada e percebe quando a fila não existe.
- **Esforço:** P (~0,5 dia).

## 5. Testes de paridade, abertura e fallback

- **Prioridade:** 2.
- **Problema observado:** o projeto usa pytest (`python3-pytest` em Build-Depends; `python -m pytest -q` no README), mas a política de testes do README não cobre as bandejas. Linux e Windows implementam abertura e histórico separadamente.
- **Proposta:** testes sem desktop, com Gio, `os.startfile`, notificações e `lpstat` simulados, verificando o mesmo comportamento nas duas plataformas para:
  - o padrão embutido;
  - a persistência e a troca sem reiniciar;
  - a abertura do "mais recente" e pelo histórico;
  - o fallback com aviso;
  - a informação da fila, inclusive a mensagem "Impressora virtual não instalada" quando `lpstat` não encontra a fila.
- **Benefício:** evita regressões e divergências entre as bandejas.
- **Esforço:** M (~2 dias).

## 6. Validação consistente de metadados

- **Prioridade:** 3.
- **Problema observado:** no Linux, `_handle_metadata` não verifica se o JSON é um objeto, ao contrário do Windows (`isinstance(metadata, dict)`). Um JSON válido que não seja objeto gera erro não tratado antes de o PDF ficar disponível para abertura.
- **Proposta:** igualar a validação nas duas plataformas e cobrir o caso nos testes da proposta 5.
- **Benefício:** notificações e aberturas confiáveis nas duas bandejas.
- **Esforço:** P (~0,5 dia).

## Ordem sugerida

1. Proposta 1: avaliação de licenças e empacotamento.
2. Propostas 3 e 2 no Linux, com fallback.
3. Propostas 3 e 2 no Windows.
4. Propostas 4 e 6.
5. Proposta 5.
6. Atualização do README (novo item de menu e preferência) e dos avisos de terceiros.
