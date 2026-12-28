"""Build the Muse viewer from the pinned KasmVNC distribution and workbench icon."""
from pathlib import Path
import re
import sys


def brand(root, workbench):
    source = workbench.read_text(encoding="utf8")
    icon, = re.findall(r'href="(data:image/svg[+]xml;base64,[A-Za-z0-9+/=]+)"', source)
    for name in ("index.html", "vnc.html"):
        path = root / name
        html = path.read_text(encoding="utf8")
        html = re.sub(r'<link rel="(?:icon|apple-touch-icon)"[^>]*>', "", html)
        html, count = re.subn(r'<h1 class="noVNC_logo">.*?</h1>',
                              f'<h1 class="noVNC_logo"><img width="28" alt="Muse" src="{icon}"></h1>', html)
        if count != 1 or "<title>KasmVNC</title>" not in html:
            raise ValueError("Unexpected viewer layout")
        head = f"""<title>Muse · 登录</title>
<link rel="icon" type="image/svg+xml" href="{icon}">
<link rel="apple-touch-icon" href="{icon}">
<style>
#noVNC_container {{ background: white center / 64px auto no-repeat url("{icon}"); }}
#noVNC_transition {{ background: white; color: #065ddd; }}
#noVNC_transition::before {{ content: ""; width: 64px; height: 64px;
  background: center / contain no-repeat url("{icon}"); }}
#noVNC_notification_overlay {{ display: none !important; }}
@media (pointer: fine) {{ #noVNC_control_bar_anchor {{ display: none !important; }} }}
</style>
<script>
const museTitle = document.title;
new MutationObserver(() => {{
  if (document.title !== museTitle) document.title = museTitle;
}}).observe(document.querySelector("title"), {{ childList: true }});
</script>"""
        html = html.replace("<title>KasmVNC</title>", "").replace("</head>", head + "</head>")
        path.write_text(html, encoding="utf8")


if __name__ == "__main__":
    brand(Path(sys.argv[1]), Path(sys.argv[2]))
