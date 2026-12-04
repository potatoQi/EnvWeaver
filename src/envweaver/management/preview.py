"""Render rollout deliverables locally for the asset viewer."""

import mimetypes
import shutil
import subprocess
import tempfile
from pathlib import Path
from threading import BoundedSemaphore

import markdown
from fastapi import HTTPException
from fastapi.responses import Response

_OFFICE = {".doc", ".docx", ".odt", ".rtf", ".ppt", ".pptx", ".odp", ".xls", ".xlsx", ".ods"}
_CONVERSIONS = BoundedSemaphore(2)
HTML_POLICY = "sandbox; default-src 'none'; style-src 'unsafe-inline'; img-src data:; base-uri 'none'; form-action 'none'"


def office_pdf(data, extension):
    if not (shutil.which("libreoffice") and shutil.which("bwrap")):
        raise ValueError("Office 预览需要在管理服务器安装 LibreOffice 和 bubblewrap")
    with _CONVERSIONS, tempfile.TemporaryDirectory(prefix="envweaver-preview-") as temp:
        root = Path(temp)
        (root / ("input" + extension)).write_bytes(data)
        command = [
            "bwrap",
            "--unshare-all",
            "--die-with-parent",
            "--new-session",
            "--ro-bind",
            "/usr",
            "/usr",
            "--symlink",
            "usr/bin",
            "/bin",
            "--symlink",
            "usr/lib",
            "/lib",
            "--symlink",
            "usr/lib64",
            "/lib64",
            "--ro-bind-try",
            "/etc/fonts",
            "/etc/fonts",
            "--ro-bind-try",
            "/etc/libreoffice",
            "/etc/libreoffice",
            "--ro-bind-try",
            "/var/cache/fontconfig",
            "/var/cache/fontconfig",
            "--dev",
            "/dev",
            "--proc",
            "/proc",
            "--tmpfs",
            "/tmp",
            "--bind",
            temp,
            "/work",
            "--clearenv",
            "--setenv",
            "HOME",
            "/tmp",
            "--setenv",
            "LANG",
            "C.UTF-8",
            "--setenv",
            "PATH",
            "/usr/bin",
            "--chdir",
            "/work",
            "libreoffice",
            "-env:UserInstallation=file:///tmp/profile",
            "--headless",
            "--convert-to",
            "pdf",
            "--outdir",
            "/work",
            "input" + extension,
        ]
        try:
            result = subprocess.run(command, timeout=90, capture_output=True)
        except subprocess.TimeoutExpired as error:
            raise ValueError("Office 预览转换超时") from error
        pdf = root / "input.pdf"
        if result.returncode or not pdf.is_file():
            raise ValueError("Office 预览转换失败，请下载原件查看")
        return pdf.read_bytes()


def preview_file(path, read):
    suffix = Path(path).suffix.lower()
    if suffix in _OFFICE:
        return Response(office_pdf(read(), suffix), media_type="application/pdf")
    if suffix in {".md", ".markdown", ".htm", ".html"}:
        text = read().decode("utf-8-sig", errors="replace")
        if suffix in {".md", ".markdown"}:
            text = markdown.markdown(text, extensions=["tables", "fenced_code"])
        return Response(
            text, media_type="text/html", headers={"Content-Security-Policy": HTML_POLICY}
        )
    if suffix in {".txt", ".log", ".json", ".jsonl", ".csv", ".tsv", ".yaml", ".yml"}:
        return Response(read(), media_type="text/plain")
    if suffix in {".pdf", ".png", ".jpg", ".jpeg", ".webp", ".gif"}:
        return Response(read(), media_type=mimetypes.guess_type("file" + suffix)[0])
    raise HTTPException(415, "此格式可下载原件查看")
