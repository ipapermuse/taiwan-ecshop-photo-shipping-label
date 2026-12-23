#!/usr/bin/env python3
r"""iPaper print agent v15 (Windows PC side).

v15: QR was FLAT (wide, short) in v14. Root cause: 300x600 is
ANISOTROPIC (head 300 dpi across, feed 600 dpi along); Sumatra/MuPDF
renders the page bitmap at 300 dpi on both axes and the driver feeds
at 600, so the printed image is compressed to half height along the
feed direction. Fix: compensate in the PDF vector layer BEFORE
printing -- scale content Y by dpi_y/dpi_x = 2.0 (and X to the 59mm
printable width), print noscale 1:1; the feed compression then lands
the QR back to square. Vector content is transformed, never
rasterised or recompressed. pdf_compensate_y=1.0 disables.

v14: PDF jobs (pdf_base64) print as VECTOR via SumatraPDF portable CLI.
Printer: per-user queue "Brother QL 62mm" if it exists, else
"Brother QL-700" (PRINT_AGENT_PRINTER overrides). Quality priority:
300x600 dpi + 62mm paper width is set in the PER-USER DEVMODE
(PRINTER_INFO_9, backed by HKCU\Printers\DevModes2) before printing --
no admin rights needed. v13 used global PRINTER_INFO_2 SetPrinter,
which needs admin and failed Win32 error 5 on BOSS PC. Sumatra CLI has
no dpi option and inherits DEVMODE (300x300 default blurred QR in v12),
so readback is verified; if 300x600 will not hold the job FAILS CLOSED
(no blurry label). Original per-user DEVMODE is restored afterwards.
No raster conversion, no image compression, no raster resampling.
QR/barcode labels must use this path (BOSS 2026-12-23).

Two-phase approval flow:
  1. Muse POSTs a pending job (image). Nothing prints.
  2. BOSS approves in chat. Only then Muse POSTs /jobs/<id>/print.
     Only that second call prints, to Brother QL 62mm if present else Brother QL-700.

Auth: every request needs header  X-Print-Token: <token>
Token source (never hard-coded): env PRINT_AGENT_TOKEN, else file
  %USERPROFILE%\\.print-agent\\token.txt   (Windows)
  ~/.print-agent/token.txt                (other OS, for testing)

Dry-run: --dry-run or env PRINT_AGENT_DRY_RUN=1 -> print step only logs
what it would print. Use this for first install test.

Stdlib only. Python 3.9+.
"""
import argparse
import base64
import hmac
import json
import os
import subprocess
import sys
import time
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

PRINTER_OVERRIDE = os.environ.get("PRINT_AGENT_PRINTER", "").strip()
# Preferred per-user queue (same QL-700 device/port/driver, preferences
# pinned 62mm + 300x600 + quality priority), else the stock queue.
PRINTER_CANDIDATES = ["Brother QL 62mm", "Brother QL-700"]
_printer_cache = {"name": None, "at": 0.0}


def _available_printers():
    """Installed printer names, or None if enumeration unavailable.
    PRINT_AGENT_PRINTERS_AVAILABLE (comma list) simulates enumeration
    for dry-run tests off Windows."""
    sim = os.environ.get("PRINT_AGENT_PRINTERS_AVAILABLE", "").strip()
    if sim:
        return [x.strip() for x in sim.split(",") if x.strip()]
    if not sys.platform.startswith("win"):
        return None
    try:
        r = subprocess.run(
            ["powershell", "-NoProfile", "-Command",
             "Get-Printer | ForEach-Object { $_.Name }"],
            timeout=30, capture_output=True, text=True)
        if r.returncode == 0:
            return [ln.strip() for ln in r.stdout.splitlines() if ln.strip()]
    except Exception as e:
        log(f"printer enumeration failed: {e}")
    return None


def resolve_printer():
    """Brother QL 62mm if installed, else Brother QL-700. Cached 30s."""
    if PRINTER_OVERRIDE:
        return PRINTER_OVERRIDE
    now = time.time()
    if _printer_cache["name"] and now - _printer_cache["at"] < 30:
        return _printer_cache["name"]
    avail = _available_printers()
    if avail is None:
        name = PRINTER_CANDIDATES[-1]
    else:
        name = next((c for c in PRINTER_CANDIDATES if c in avail),
                    PRINTER_CANDIDATES[-1])
    if name != _printer_cache["name"]:
        log(f"printer selected: {name!r} (available={avail})")
    _printer_cache.update(name=name, at=now)
    return name
JOBS_DIR = Path(os.environ.get("PRINT_AGENT_JOBS", Path.home() / ".print-agent" / "jobs"))
MAX_BYTES = 20 * 1024 * 1024
JOB_TTL_SEC = 30 * 60  # pending jobs expire; stale approval cannot print
VERSION = "v15"
# QL-700 fixed: 62mm roll, 300x600 dpi, ALWAYS (barcode rule, BOSS
# 2026-12-23). SumatraPDF CLI has no dpi/paper option and inherits the
# driver DEVMODE (300x300 default = blurry QR, v12 bug). v14 sets the
# PER-USER DEVMODE (PRINTER_INFO_9 / HKCU DevModes2, no admin) before
# every PDF print, verifies readback, fails closed if not 300x600, and
# restores the original per-user DEVMODE after. Global PRINTER_INFO_2
# SetPrinter (v13) needs admin -> Win32 error 5; removed.
PAPER_MM = 62
DPI = (300, 600)

jobs = {}  # id -> {path, name, created, status}


def load_token():
    tok = os.environ.get("PRINT_AGENT_TOKEN", "").strip()
    if tok:
        return tok
    f = Path.home() / ".print-agent" / "token.txt"
    if f.exists():
        return f.read_text(encoding="utf-8").strip()
    return ""


TOKEN = load_token()
DRY_RUN = os.environ.get("PRINT_AGENT_DRY_RUN") == "1"


def log(*a):
    print(time.strftime("%H:%M:%S"), *a, flush=True)


def print_image_windows(path: Path):
    """Print an image via .NET System.Drawing (built into Windows).

    Scales to fit printable width (QL-700: 62mm roll, ~59mm printable),
    zero margins, keeps aspect ratio. DK roll size is auto-detected by
    the printer/driver; we do not force a paper size.
    """
    ps = r"""
param([string]$Img, [string]$Printer)
Add-Type -AssemblyName System.Drawing
$image = [System.Drawing.Image]::FromFile($Img)
$doc = New-Object System.Drawing.Printing.PrintDocument
$doc.PrinterSettings.PrinterName = $Printer
if (-not $doc.PrinterSettings.IsValid) { throw "Printer not found: $Printer" }
$doc.DefaultPageSettings.Margins = New-Object System.Drawing.Printing.Margins(0,0,0,0)
$res = New-Object System.Drawing.Printing.PrinterResolution
$res.Kind = [System.Drawing.Printing.PrinterResolutionKind]::Custom
$res.X = 300; $res.Y = 600
$doc.DefaultPageSettings.PrinterResolution = $res
$doc.add_PrintPage({
  param($sender, $e)
  $area = $e.PageBounds
  $scale = [Math]::Min($area.Width / $image.Width, $area.Height / $image.Height)
  $w = [int]($image.Width * $scale); $h = [int]($image.Height * $scale)
  $e.Graphics.InterpolationMode = [System.Drawing.Drawing2D.InterpolationMode]::NearestNeighbor
  $e.Graphics.PixelOffsetMode = [System.Drawing.Drawing2D.PixelOffsetMode]::Half
  $e.Graphics.DrawImage($image, 0, 0, $w, $h)
  $e.HasMorePages = $false
})
$doc.Print()
$image.Dispose(); $doc.Dispose()
"""
    script = JOBS_DIR / "_print_image.ps1"
    script.write_text(ps, encoding="utf-8")
    subprocess.run(
        ["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass",
         "-File", str(script), "-Img", str(path), "-Printer", resolve_printer()],
        check=True, timeout=120,
    )


def find_sumatra():
    """Locate SumatraPDF.exe: env, beside this agent, standard installs."""
    cands = []
    env = os.environ.get("PRINT_AGENT_SUMATRA", "").strip()
    if env:
        cands.append(Path(env))
    here = Path(__file__).resolve().parent
    cands += [here / "SumatraPDF.exe", Path(r"C:\print-agent\SumatraPDF.exe")]
    local = os.environ.get("LOCALAPPDATA", "")
    if local:
        cands.append(Path(local) / "SumatraPDF" / "SumatraPDF.exe")
    for base in (os.environ.get("ProgramFiles", ""), os.environ.get("ProgramFiles(x86)", "")):
        if base:
            cands.append(Path(base) / "SumatraPDF" / "SumatraPDF.exe")
    for c in cands:
        if c.is_file():
            return c
    return None


def crop_pdf_vector(src: Path, page_no: int, crop_box_pts, compensate_y=2.0):
    """Extract one page, crop to crop_box_pts, and (v15) compensate the
    300x600 anisotropic feed compression: content is scaled X to the
    59mm printable width and Y by the same factor times compensate_y
    (= dpi_y/dpi_x = 2.0), so after the printer compresses the feed
    direction to half height the QR/barcode lands square again.
    Vector content is transformed only (pypdf CTM); nothing is
    rasterised or recompressed. crop_box_pts = [x0,y0,x1,y1] in PDF
    points, origin bottom-left. compensate_y=1.0 = plain crop.
    Returns (out_path, page_w_mm, page_h_mm)."""
    try:
        from pypdf import PdfReader, PdfWriter
        from pypdf.generic import RectangleObject
    except ImportError as e:
        raise RuntimeError("crop_box_pts needs pypdf: python -m pip install pypdf") from e
    reader = PdfReader(str(src))
    if not 1 <= page_no <= len(reader.pages):
        raise RuntimeError(f"pdf_page {page_no} out of range, PDF has {len(reader.pages)} page(s)")
    page = reader.pages[page_no - 1]
    x0, y0, x1, y1 = (float(v) for v in crop_box_pts)
    w_pts, h_pts = x1 - x0, y1 - y0
    writer = PdfWriter()
    writer.add_page(page)
    page = writer.pages[0]  # pypdf>=7: transform only after writer owns page
    if compensate_y and compensate_y != 1.0:
        # Scale to 59mm printable width; Y pre-stretched by compensate_y
        # to cancel the 600dpi feed compression. Print noscale after.
        target_w_pts = 59.0 / 25.4 * 72.0
        sx = target_w_pts / w_pts
        sy = sx * compensate_y
        page.add_transformation((sx, 0, 0, sy, -x0 * sx, -y0 * sy))
        box = RectangleObject([0, 0, target_w_pts, h_pts * sy])
        page.mediabox = box
        page.cropbox = box
        out_w_mm, out_h_mm = 59.0, h_pts * sy / 72.0 * 25.4
    else:
        box = RectangleObject([x0, y0, x1, y1])
        page.cropbox = box
        page.mediabox = box
        out_w_mm = w_pts / 72.0 * 25.4
        out_h_mm = h_pts / 72.0 * 25.4
    out = src.with_name(src.stem + "-cropped.pdf")
    with open(out, "wb") as f:
        writer.write(f)
    log(f"crop+compensate: src {w_pts/72*25.4:.1f}x{h_pts/72*25.4:.1f}mm "
        f"compensate_y={compensate_y} -> page {out_w_mm:.1f}x{out_h_mm:.1f}mm "
        f"(feed halves height -> printed {out_w_mm:.1f}x{out_h_mm/2:.1f}mm, QR square)")
    return out, out_w_mm, out_h_mm


DEVMODE_PS = r"""
param([string]$Printer, [string]$Mode, [string]$BackupFile)
$ErrorActionPreference = 'Stop'
# v14: PER-USER DEVMODE only (PRINTER_INFO_9, HKCU\Printers\DevModes2).
# No admin rights: OpenPrinter with PRINTER_ACCESS_USE (0x8), never
# PRINTER_ACCESS_ADMINISTER, and SetPrinter level 9 (per-user), never
# level 2 (global, needs admin -> Win32 error 5 in v13).
Add-Type -TypeDefinition @"
using System;
using System.Runtime.InteropServices;
public static class DevModeHelper {
  [DllImport("winspool.drv", CharSet=CharSet.Unicode, SetLastError=true)]
  public static extern bool OpenPrinter(string name, out IntPtr h, IntPtr defaults);
  [DllImport("winspool.drv", SetLastError=true)]
  public static extern bool ClosePrinter(IntPtr h);
  [DllImport("winspool.drv", CharSet=CharSet.Unicode, SetLastError=true)]
  public static extern int DocumentProperties(IntPtr hwnd, IntPtr h, string name, IntPtr outDev, IntPtr inDev, int mode);
  [DllImport("winspool.drv", CharSet=CharSet.Unicode, SetLastError=true)]
  public static extern bool GetPrinter(IntPtr h, int level, IntPtr buf, int size, out int needed);
  [DllImport("winspool.drv", CharSet=CharSet.Unicode, SetLastError=true)]
  public static extern bool SetPrinter(IntPtr h, int level, IntPtr buf, int cmd);
}
"@
# DEVMODEW field offsets (bytes): dmFields=72, dmPaperWidth=82,
# dmPrintQuality=90 (x dpi), dmYResolution=96 (y dpi)
function Get-MergedDevMode([IntPtr]$h) {
  # DocumentProperties copy = effective DEVMODE for this user.
  $size = [DevModeHelper]::DocumentProperties([IntPtr]::Zero, $h, $Printer, [IntPtr]::Zero, [IntPtr]::Zero, 0)
  if ($size -le 0) { throw "DocumentProperties size failed" }
  $ptr = [Runtime.InteropServices.Marshal]::AllocHGlobal($size)
  try {
    $r = [DevModeHelper]::DocumentProperties([IntPtr]::Zero, $h, $Printer, $ptr, [IntPtr]::Zero, 2)
    if ($r -lt 0) { throw "DocumentProperties copy failed ($r)" }
    $bytes = New-Object byte[] $size
    [Runtime.InteropServices.Marshal]::Copy($ptr, $bytes, 0, $size)
    return ,$bytes
  } finally { [Runtime.InteropServices.Marshal]::FreeHGlobal($ptr) }
}
function Set-UserDevMode([IntPtr]$h, [byte[]]$bytes) {
  # PRINTER_INFO_9 = single pDevMode pointer; level 9 = per-user defaults.
  $dev = [Runtime.InteropServices.Marshal]::AllocHGlobal($bytes.Length)
  $info = [Runtime.InteropServices.Marshal]::AllocHGlobal([IntPtr]::Size)
  try {
    [Runtime.InteropServices.Marshal]::Copy($bytes, 0, $dev, $bytes.Length)
    [Runtime.InteropServices.Marshal]::WriteIntPtr($info, 0, $dev)
    if (-not [DevModeHelper]::SetPrinter($h, 9, $info, 0)) {
      throw "SetPrinter level9 (per-user) failed, Win32 error $([Runtime.InteropServices.Marshal]::GetLastWin32Error())"
    }
  } finally {
    [Runtime.InteropServices.Marshal]::FreeHGlobal($info)
    [Runtime.InteropServices.Marshal]::FreeHGlobal($dev)
  }
}
function Read-Fields([byte[]]$b) {
  return @{
    paper_width_tenths_mm = [BitConverter]::ToInt16($b, 82)
    dpi_x = [BitConverter]::ToInt16($b, 90)
    dpi_y = [BitConverter]::ToInt16($b, 96)
  }
}
# PRINTER_DEFAULTS { pDatatype, pDevMode, DesiredAccess=PRINTER_ACCESS_USE }
$defaults = [Runtime.InteropServices.Marshal]::AllocHGlobal([IntPtr]::Size * 2 + 4)
[Runtime.InteropServices.Marshal]::WriteIntPtr($defaults, 0, [IntPtr]::Zero)
[Runtime.InteropServices.Marshal]::WriteIntPtr($defaults, [IntPtr]::Size, [IntPtr]::Zero)
[Runtime.InteropServices.Marshal]::WriteInt32($defaults, [IntPtr]::Size * 2, 0x00000008)
$h = [IntPtr]::Zero
try {
  if (-not [DevModeHelper]::OpenPrinter($Printer, [ref]$h, $defaults)) {
    throw "OpenPrinter failed: $Printer (Win32 $([Runtime.InteropServices.Marshal]::GetLastWin32Error()))"
  }
  if ($Mode -eq 'Set') {
    $orig = Get-MergedDevMode $h
    [IO.File]::WriteAllText($BackupFile, [Convert]::ToBase64String($orig))
    $b = [byte[]]$orig.Clone()
    $fields = [BitConverter]::ToUInt32($b, 72)
    # DM_PAPERWIDTH=0x8 DM_PRINTQUALITY=0x400 DM_YRESOLUTION=0x2000
    # 300x600 = Brother "give priority to print quality" resolution.
    $fields = $fields -bor 0x8 -bor 0x400 -bor 0x2000
    [BitConverter]::GetBytes([uint32]$fields).CopyTo($b, 72)
    [BitConverter]::GetBytes([int16]620).CopyTo($b, 82)   # 62.0mm
    [BitConverter]::GetBytes([int16]300).CopyTo($b, 90)   # dpi x
    [BitConverter]::GetBytes([int16]600).CopyTo($b, 96)   # dpi y
    # Let the driver validate/merge (DM_MODIFY|DM_COPY = 8|2); it may snap values.
    $inPtr = [Runtime.InteropServices.Marshal]::AllocHGlobal($b.Length)
    $outPtr = [Runtime.InteropServices.Marshal]::AllocHGlobal($b.Length)
    try {
      [Runtime.InteropServices.Marshal]::Copy($b, 0, $inPtr, $b.Length)
      $r = [DevModeHelper]::DocumentProperties([IntPtr]::Zero, $h, $Printer, $outPtr, $inPtr, 10)
      if ($r -lt 0) { throw "DocumentProperties modify failed ($r)" }
      [Runtime.InteropServices.Marshal]::Copy($outPtr, $b, 0, $b.Length)
    } finally {
      [Runtime.InteropServices.Marshal]::FreeHGlobal($inPtr)
      [Runtime.InteropServices.Marshal]::FreeHGlobal($outPtr)
    }
    $v = Read-Fields $b
    if ($v.dpi_x -ne 300 -or $v.dpi_y -ne 600) {
      throw "driver snapped resolution to $($v.dpi_x)x$($v.dpi_y), refusing to print blurry barcode"
    }
    Set-UserDevMode $h $b
    $back = Read-Fields (Get-MergedDevMode $h)
    if ($back.dpi_x -ne 300 -or $back.dpi_y -ne 600 -or $back.paper_width_tenths_mm -ne 620) {
      throw "per-user DEVMODE readback $($back.dpi_x)x$($back.dpi_y) width=$($back.paper_width_tenths_mm), refusing to print"
    }
    @{ ok=$true; mode='Set'; scope='per-user'; dpi_x=$back.dpi_x; dpi_y=$back.dpi_y; paper_width_tenths_mm=$back.paper_width_tenths_mm } | ConvertTo-Json -Compress
  } elseif ($Mode -eq 'Restore') {
    if (Test-Path $BackupFile) {
      $orig = [Convert]::FromBase64String([IO.File]::ReadAllText($BackupFile))
      Set-UserDevMode $h $orig
      Remove-Item $BackupFile -Force
      $back = Read-Fields (Get-MergedDevMode $h)
      @{ ok=$true; mode='Restore'; scope='per-user'; dpi_x=$back.dpi_x; dpi_y=$back.dpi_y; paper_width_tenths_mm=$back.paper_width_tenths_mm } | ConvertTo-Json -Compress
    } else {
      @{ ok=$true; mode='Restore'; scope='per-user'; note='no backup' } | ConvertTo-Json -Compress
    }
  } else { throw "bad Mode $Mode" }
} finally {
  if ($h -ne [IntPtr]::Zero) { [void][DevModeHelper]::ClosePrinter($h) }
  [Runtime.InteropServices.Marshal]::FreeHGlobal($defaults)
}
"""


def _run_devmode_ps(mode):
    script = JOBS_DIR / "_devmode.ps1"
    JOBS_DIR.mkdir(parents=True, exist_ok=True)
    script.write_text(DEVMODE_PS, encoding="utf-8")
    backup = JOBS_DIR / "_devmode-backup.b64"
    r = subprocess.run(
        ["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass",
         "-File", str(script), "-Printer", resolve_printer(), "-Mode", mode,
         "-BackupFile", str(backup)],
        timeout=60, capture_output=True, text=True)
    out = (r.stdout or "").strip().splitlines()
    log(f"user-devmode {mode}: rc={r.returncode} {out[-1] if out else ''} {(r.stderr or '').strip()[:300]}")
    if r.returncode != 0:
        raise RuntimeError(f"per-user DEVMODE {mode} failed: {(r.stderr or r.stdout).strip()[:500]}")
    return json.loads(out[-1]) if out else {}


def force_devmode_300x600():
    """Force PER-USER DEVMODE to 300x600 + 62mm (quality priority),
    verified readback; fail closed. No admin (PRINTER_INFO_9)."""
    info = _run_devmode_ps("Set")
    if info.get("dpi_x") != 300 or info.get("dpi_y") != 600:
        raise RuntimeError(f"per-user DEVMODE not 300x600 after force: {info}; not printing")
    return info


def restore_devmode():
    try:
        _run_devmode_ps("Restore")
    except Exception as e:  # print already happened; warn loudly, do not mask it
        log(f"WARNING: per-user DEVMODE restore failed: {e}")


def print_pdf_windows(job):
    """Print a PDF page as vector via SumatraPDF CLI.

    Command: SumatraPDF.exe -print-to "<Brother QL 62mm|Brother QL-700>"
             -print-settings "<page>,<scale>" file.pdf
    scale: "noscale" = 1:1 actual size (default); "shrink" = vector-scale
    down to the 62mm roll only when the cropped label is wider than the
    roll -- Sumatra/MuPDF renders vectors at printer resolution either
    way, so QR modules stay crisp (unlike raster image resampling).
    v14: resolution 300x600 + paper 62mm (quality priority) is set in
    the PER-USER DEVMODE (PRINTER_INFO_9, no admin; v13 global level-2
    SetPrinter failed error 5), verified readback, fail closed, because
    Sumatra inherits DEVMODE and v12 printed 300x300 default = blurry.
    """
    exe = find_sumatra()
    if not exe:
        raise RuntimeError("SumatraPDF.exe not found; run setup (downloads portable) "
                           "or set PRINT_AGENT_SUMATRA")
    path = Path(job["path"])
    page_no = int(job.get("pdf_page", 2))
    scale = job.get("pdf_scale", "noscale")
    if scale not in ("noscale", "shrink", "fit"):
        raise RuntimeError(f"bad pdf_scale {scale!r}")
    if job.get("crop_box_pts"):
        comp = float(job.get("pdf_compensate_y", 2.0))
        path, _w, _h = crop_pdf_vector(path, page_no, job["crop_box_pts"], comp)
        page_no = 1  # cropped file has exactly one page
        if comp != 1.0:
            # Compensated page is already 59mm wide; shrink/fit would
            # rescale it back and undo the aspect compensation.
            scale = "noscale"
    settings = f"{page_no},{scale}"
    printer = resolve_printer()
    cmd = [str(exe), "-print-to", printer, "-print-settings", settings, str(path)]
    log(f"pdf vector print: {cmd} (per-user DEVMODE 300x600 paper62mm quality-priority compensate_y={job.get('pdf_compensate_y', 2.0)})")
    force_devmode_300x600()
    try:
        r = subprocess.run(cmd, timeout=120, capture_output=True, text=True)
    finally:
        restore_devmode()
    if r.returncode != 0:
        raise RuntimeError(f"SumatraPDF exit {r.returncode}: {(r.stderr or r.stdout).strip()[:500]}")


def do_print(job):
    if DRY_RUN:
        log(f"[dry-run] would print {job.get('kind','image')} {job['path']} page={job.get('pdf_page','-')} scale={job.get('pdf_scale','-')} crop={job.get('crop_box_pts')} -> {resolve_printer()} paper={PAPER_MM}mm dpi={DPI[0]}x{DPI[1]} user_devmode=300x600+62mm quality-priority verified-readback fail-closed restore-after no-admin compensate_y={job.get('pdf_compensate_y',2.0)}")
        return "dry-run"
    if sys.platform.startswith("win"):
        if job.get("kind") == "pdf":
            print_pdf_windows(job)
        else:
            print_image_windows(Path(job["path"]))
        return "printed"
    raise RuntimeError("real printing only implemented on Windows; use --dry-run here")


class Handler(BaseHTTPRequestHandler):
    def _send(self, code, obj):
        body = json.dumps(obj).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _authed(self):
        given = self.headers.get("X-Print-Token", "")
        return bool(TOKEN) and hmac.compare_digest(given, TOKEN)

    def do_GET(self):
        if self.path == "/health":
            return self._send(200, {"ok": True, "version": VERSION, "printer": resolve_printer(), "printer_candidates": PRINTER_CANDIDATES, "dry_run": DRY_RUN, "paper_mm": PAPER_MM, "dpi": list(DPI), "pdf_vector": True, "user_devmode": "per-user PRINTER_INFO_9 300x600+paper62mm quality-priority verified-readback fail-closed no-admin", "aspect_compensation": "crop jobs pre-stretch PDF Y x2.0 (pdf_compensate_y) to cancel 300x600 feed compression, QR square, noscale", "sumatra": str(find_sumatra() or ""),
                                    "pending": sum(1 for j in jobs.values() if j["status"] == "pending")})
        return self._send(404, {"error": "not found"})

    def do_POST(self):
        if not self._authed():
            return self._send(401, {"error": "bad or missing X-Print-Token"})
        length = int(self.headers.get("Content-Length", 0))
        if length > MAX_BYTES:
            return self._send(413, {"error": "too large"})
        raw = self.rfile.read(length) if length else b"{}"
        try:
            data = json.loads(raw or b"{}")
        except json.JSONDecodeError:
            return self._send(400, {"error": "invalid json"})

        if self.path == "/jobs":
            is_pdf = bool(data.get("pdf_base64"))
            b64 = data.get("pdf_base64", "") if is_pdf else data.get("image_base64", "")
            name = Path(data.get("filename", "label.pdf" if is_pdf else "label.png")).name
            suffix = Path(name).suffix.lower()
            if is_pdf and suffix != ".pdf":
                return self._send(400, {"error": "pdf jobs need .pdf filename"})
            if not is_pdf and suffix not in (".png", ".jpg", ".jpeg"):
                return self._send(400, {"error": "only pdf_base64 or png/jpg image jobs"})
            try:
                blob = base64.b64decode(b64, validate=True)
            except Exception:
                return self._send(400, {"error": "base64 invalid"})
            if not blob:
                return self._send(400, {"error": "empty file"})
            if is_pdf and not blob.startswith(b"%PDF"):
                return self._send(400, {"error": "pdf_base64 is not a PDF"})
            pdf_page = data.get("pdf_page", 2)
            pdf_scale = data.get("pdf_scale", "noscale")
            crop = data.get("crop_box_pts")
            comp_y = data.get("pdf_compensate_y", 2.0)
            if is_pdf:
                if not isinstance(pdf_page, int) or pdf_page < 1:
                    return self._send(400, {"error": "pdf_page must be int >= 1"})
                if pdf_scale not in ("noscale", "shrink", "fit"):
                    return self._send(400, {"error": "pdf_scale must be noscale/shrink/fit"})
                if crop is not None and not (isinstance(crop, list) and len(crop) == 4
                        and all(isinstance(v, (int, float)) for v in crop)
                        and crop[2] > crop[0] and crop[3] > crop[1]):
                    return self._send(400, {"error": "crop_box_pts must be [x0,y0,x1,y1] pts"})
                if not isinstance(comp_y, (int, float)) or not 0.25 <= comp_y <= 4.0:
                    return self._send(400, {"error": "pdf_compensate_y must be 0.25..4.0"})
            jid = uuid.uuid4().hex[:12]
            JOBS_DIR.mkdir(parents=True, exist_ok=True)
            path = JOBS_DIR / f"{jid}-{name}"
            path.write_bytes(blob)
            jobs[jid] = {"path": str(path), "name": name, "created": time.time(),
                         "status": "pending", "note": data.get("note", ""),
                         "kind": "pdf" if is_pdf else "image",
                         "pdf_page": pdf_page, "pdf_scale": pdf_scale,
                         "crop_box_pts": crop, "pdf_compensate_y": comp_y}
            log(f"pending job {jid} {name} ({len(blob)} bytes) kind={jobs[jid]['kind']} page={pdf_page} scale={pdf_scale} crop={crop} note={data.get('note','')!r} -- NOT printed, waiting approval")
            return self._send(201, {"job_id": jid, "status": "pending", "kind": jobs[jid]["kind"],
                                    "message": "not printed; approve in chat, then POST /jobs/<id>/print"})

        if self.path.startswith("/jobs/") and self.path.endswith("/print"):
            jid = self.path.split("/")[2]
            job = jobs.get(jid)
            if not job:
                return self._send(404, {"error": "unknown job"})
            if job["status"] != "pending":
                return self._send(409, {"error": f"job already {job['status']}"})
            if time.time() - job["created"] > JOB_TTL_SEC:
                job["status"] = "expired"
                return self._send(410, {"error": "job expired, resend"})
            try:
                result = do_print(job)
            except Exception as e:
                job["status"] = "failed"
                log(f"job {jid} FAILED: {e}")
                return self._send(500, {"error": str(e)})
            job["status"] = "printed" if result == "printed" else "dry-run-done"
            log(f"job {jid} {job['status']} -> {resolve_printer()}")
            return self._send(200, {"job_id": jid, "status": job["status"], "printer": resolve_printer()})

        if self.path.startswith("/jobs/") and self.path.endswith("/cancel"):
            jid = self.path.split("/")[2]
            job = jobs.get(jid)
            if not job:
                return self._send(404, {"error": "unknown job"})
            job["status"] = "cancelled"
            return self._send(200, {"job_id": jid, "status": "cancelled"})

        return self._send(404, {"error": "not found"})

    def log_message(self, *a):
        pass


def main():
    global DRY_RUN
    ap = argparse.ArgumentParser()
    ap.add_argument("--host", default="0.0.0.0", help="bind host (Tailscale IP recommended)")
    ap.add_argument("--port", type=int, default=8765)
    ap.add_argument("--dry-run", action="store_true")
    args = ap.parse_args()
    if args.dry_run:
        DRY_RUN = True
    if not TOKEN:
        print("ERROR: no token. Set PRINT_AGENT_TOKEN env or create "
              f"{Path.home() / '.print-agent' / 'token.txt'}", file=sys.stderr)
        return 2
    JOBS_DIR.mkdir(parents=True, exist_ok=True)
    srv = ThreadingHTTPServer((args.host, args.port), Handler)
    log(f"print-agent listening {args.host}:{args.port} printer={resolve_printer()!r} candidates={PRINTER_CANDIDATES} dry_run={DRY_RUN}")
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
