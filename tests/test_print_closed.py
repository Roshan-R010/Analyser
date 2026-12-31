"""The browser that prints a report reaches no address and runs no JavaScript, whatever is in the page."""
import socket
import threading

import pdfplumber

from analyser.report.render import print_pdf


def test_printing_reaches_nothing_and_runs_no_script(tmp_path):
    server = socket.create_server(("127.0.0.1", 0))
    reached = []

    def listen():
        while True:
            try:
                connection, _ = server.accept()
            except OSError:
                return
            reached.append(1)
            connection.close()

    threading.Thread(target=listen, daemon=True).start()
    at = f"127.0.0.1:{server.getsockname()[1]}"
    html = f"""<head><link rel="preconnect" href="http://{at}"><link rel="stylesheet" href="http://{at}/a.css">
      <style>p {{ background-image: url(http://{at}/b.png) }}</style></head>
      <body><p>Report text</p><img src="http://{at}/c.png"><iframe src="http://{at}/d"></iframe>
      <script>document.body.append("SCRIPT RAN"); new WebSocket("ws://{at}/e")</script></body>"""
    try:
        out = print_pdf(html, tmp_path / "report.pdf")
    finally:
        server.close()
    with pdfplumber.open(out) as pdf:
        text = pdf.pages[0].extract_text()
    assert "Report text" in text
    assert "SCRIPT RAN" not in text
    assert not reached
