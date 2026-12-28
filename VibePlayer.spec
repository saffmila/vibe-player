# -*- mode: python ; coding: utf-8 -*-

import os
from pathlib import Path
from PyInstaller.utils.hooks import (
    collect_all,
    collect_data_files,
    collect_submodules,
)

try:
    _ROOT = Path(__file__).resolve().parent
except NameError:
    # PyInstaller can execute spec without __file__ in some contexts.
    _ROOT = Path.cwd()
_MODELS_DIR = _ROOT / "app" / "models"
_INCLUDE_LOCAL_MODELS = os.environ.get("VP_INCLUDE_LOCAL_MODELS", "").strip() == "1"

_datas = [
    # GUI prvky a ikony
    ("app/assets", "assets"),
    ("app/icons", "icons"),
    # CLIP/YOLO tagging: UTF-8 tag lists and hints (not Python modules)
    ("app/tag_engine", "tag_engine"),
    # Pluginy
    ("app/plugins", "plugins"),
    # SeedVR2: plugins import these; runner venv also runs worker/bootstrap as
    # scripts and needs the .py files on disk next to the exe (not only in PYZ).
    ("app/seedvr2_progress.py", "."),
    ("app/seedvr2_persistent_worker.py", "."),
    ("app/seedvr2_cli_bootstrap.py", "."),
    ("app/seedvr2_preview_hook.py", "."),
    # Nastroje jako FFmpeg
    ("tools/ffmpeg/bin", "tools/ffmpeg/bin"),
    # Splash screen (pokud je uvnitr app)
    ("app/splash_image.py", "."),
    # Windows file-association helpers for the portable build
    ("register_file_associations.bat", "."),
    ("unregister_file_associations.bat", "."),
]

# Required for CLIP runtime: ships open_clip BPE vocabulary file
# (e.g. bpe_simple_vocab_16e6.txt.gz), which is not a Python module.
_datas += collect_data_files("open_clip")

# Dynamically imported AI deps (BiRefNet trust_remote_code + open_clip extras).
# Without these, portable builds prompt for pip installs that cannot work frozen.
# BiRefNet remote modeling (ZhengPeng7/BiRefNet birefnet.py) imports:
#   einops, kornia.filters, timm, torch, torchvision, transformers, numpy
#
# kornia/einops MUST ship as on-disk .py (collect_all), not only PYZ:
# TorchScript/kornia calls inspect.getsource() and fails with
# "Can't get source for … make sure original .py files are available."
_AI_SOURCE_ON_DISK_PACKAGES = (
    "kornia",
    "einops",
)
_AI_RUNTIME_PACKAGES = (
    "kornia_rs",       # binary helper imported by kornia
    "ftfy",            # open_clip tokenizer
    "dill",            # open_clip / serialization
    "huggingface_hub", # BiRefNet Install weights / transformers downloads
)

_ai_hiddenimports = []
_ai_binaries = []
for _pkg in _AI_SOURCE_ON_DISK_PACKAGES:
    _pkg_datas, _pkg_bins, _pkg_hidden = collect_all(_pkg)
    _datas += _pkg_datas
    _ai_binaries += _pkg_bins
    _ai_hiddenimports += _pkg_hidden
for _pkg in _AI_RUNTIME_PACKAGES:
    _datas += collect_data_files(_pkg)
    _ai_hiddenimports += collect_submodules(_pkg)

# Volitelne: local modely pribal jen pokud fyzicky existuji
# a je explicitne zapnuty opt-in pres VP_INCLUDE_LOCAL_MODELS=1.
if _INCLUDE_LOCAL_MODELS and _MODELS_DIR.is_dir():
    _datas.append(("app/models", "models"))

# AVIF decoder: native extension + libavif codecs must ship with frozen builds.
try:
    _avif_datas, _avif_bins, _avif_hidden = collect_all("pillow_avif")
    _datas += _avif_datas
    _ai_binaries += _avif_bins
    _ai_hiddenimports += _avif_hidden
except Exception:
    pass

a = Analysis(
    ['app\\main.py'],
    pathex=[],
    binaries=_ai_binaries,
    datas=_datas,
    # Sem se píšou moduly, které PyInstaller sám nenašel.
    # seedvr2_progress is only imported from plugins/ (datas), so Analysis
    # does not pick it up unless listed here.
    hiddenimports=[
        'PIL._tkinter_finder',
        'psd_tools',
        'pillow_avif',
        'pillow_avif.AvifImagePlugin',
        'seedvr2_progress',
        'seedvr2_config',
        'seedvr2_runner_setup',
        'seedvr2_weights_setup',
        'seedvr2_worker_host',
        'seedvr2_preview_hook',
        'rife_config',
        'rife_setup',
        'rife_pipeline',
        'rife_dialog',
        # Dynamically imported from app/plugins/ (shipped in datas, not analyzed).
        'topaz_config',
        'topaz_favorites',
        'topaz_pipeline',
        'topaz_upscale_dialog',
        'spandrel_config',
        'spandrel_favorites',
        'spandrel_pipeline',
        'spandrel_preview_window',
        'spandrel_setup',
        'spandrel_weights_setup',
        'spandrel_worker',
        'spandrel_worker_host',
        'birefnet_config',
        'birefnet_dialog',
        'birefnet_mask',
        'birefnet_pipeline',
        'birefnet_preview_hook',
        'birefnet_weights_setup',
    ] + _ai_hiddenimports,
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=[],
    noarchive=False,
    optimize=0,
)


def _print_largest_binaries(binaries, top_n=10):
    """Print the largest packaged binary files for build diagnostics."""
    sized = []
    for entry in binaries:
        if not isinstance(entry, tuple) or len(entry) < 2:
            continue
        src_path = entry[1]
        try:
            size = Path(src_path).stat().st_size
        except OSError:
            continue
        sized.append((size, entry[0], src_path))

    sized.sort(reverse=True, key=lambda item: item[0])
    print("\n[build diagnostics] Top {} largest binaries:".format(top_n))
    if not sized:
        print("[build diagnostics] No binaries found.")
        return

    for idx, (size, name, src_path) in enumerate(sized[:top_n], start=1):
        size_mb = size / (1024 * 1024)
        print(
            "[build diagnostics] {:>2}. {:8.2f} MB  {} ({})".format(
                idx, size_mb, name, src_path
            )
        )


_print_largest_binaries(a.binaries, top_n=10)
pyz = PYZ(a.pure)

exe = EXE(
    pyz,
    a.scripts,
    [],
    exclude_binaries=True,
    name='VibePlayer',
    # PyInstaller 6 default: DLL a data v podslozce _internal — bez ni exe hlasi chybejici python311.dll.
    # Tecka = stare onedir rozlozeni (vse vedle VibePlayer.exe v dist\VibePlayer\).
    contents_directory='.',
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=True,
    console=False, # Zajišťuje, že na pozadí nepoběží černý terminál
    disable_windowed_traceback=False,
    argv_emulation=False,
    target_arch=None,
    codesign_identity=None,
    entitlements_file=None,
    icon='app/icons/vibe_player.ico',
)
coll = COLLECT(
    exe,
    a.binaries,
    a.datas,
    strip=False,
    upx=True,
    upx_exclude=[],
    name='VibePlayer',
)