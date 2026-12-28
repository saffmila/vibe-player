"""
spandrel_post_process.py — Shared post-upscale enhancement contract + CPU pipeline.

One settings dict drives Crop Preview, Start, 1-click Favorites, and Batch Convert.
Unknown keys are ignored so sliders can be added or removed without breaking
saved presets, defaults, or favorites.

Pipeline (luma / Y in YCrCb, skip any step whose value is 0):
  1. micro_contrast  — wide-radius gentle USM
  2. skin_contrast   — feathered skin-tone local contrast
  3. sharpen         — luma USM (strength + radius)
  4. grain           — monochrome luma grain, strictly last
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from PIL import Image

# Slider metadata is the single source of truth for Upscale dialog + Crop Preview.
POST_PROCESS_SLIDERS: tuple[dict[str, Any], ...] = (
    {
        "key": "sharpen_strength",
        "label": "Sharpen",
        "from_": 0.0,
        "to": 100.0,
        "steps": 100,
        "decimals": 0,
        "suffix": "%",
        "default": 35.0,
    },
    {
        "key": "sharpen_radius",
        "label": "Radius",
        "from_": 0.5,
        "to": 3.5,
        "steps": 30,
        "decimals": 1,
        "suffix": "",
        "default": 1.2,
    },
    {
        "key": "micro_contrast",
        "label": "Micro",
        "from_": 0.0,
        "to": 1.0,
        "steps": 100,
        "decimals": 2,
        "suffix": "",
        "default": 0.0,
    },
    {
        "key": "skin_contrast",
        "label": "Skin",
        "from_": 0.0,
        "to": 1.0,
        "steps": 100,
        "decimals": 2,
        "suffix": "",
        "default": 0.0,
    },
    {
        "key": "grain",
        "label": "Grain",
        "from_": 0.0,
        "to": 1.0,
        "steps": 100,
        "decimals": 2,
        "suffix": "",
        "default": 0.0,
    },
)

_SLIDER_BY_KEY = {str(item["key"]): item for item in POST_PROCESS_SLIDERS}
_KNOWN_KEYS = frozenset({"enabled", *(item["key"] for item in POST_PROCESS_SLIDERS)})

_DEFAULT_SHARPEN_STRENGTH = 35.0
_DEFAULT_SHARPEN_RADIUS = 1.2
_GRAIN_SEED = 0x51A7C0DE
_SHARPEN_THRESHOLD = 2.0


@dataclass
class PostProcessSettings:
    enabled: bool = False
    sharpen_strength: float = _DEFAULT_SHARPEN_STRENGTH
    sharpen_radius: float = _DEFAULT_SHARPEN_RADIUS
    micro_contrast: float = 0.0
    skin_contrast: float = 0.0
    grain: float = 0.0

    def to_dict(self) -> dict[str, Any]:
        return {
            "enabled": bool(self.enabled),
            "sharpen_strength": float(self.sharpen_strength),
            "sharpen_radius": float(self.sharpen_radius),
            "micro_contrast": float(self.micro_contrast),
            "skin_contrast": float(self.skin_contrast),
            "grain": float(self.grain),
        }


def default_post_process() -> dict[str, Any]:
    return PostProcessSettings().to_dict()


def _as_bool(value: Any, default: bool = False) -> bool:
    if isinstance(value, bool):
        return value
    if value is None:
        return default
    if isinstance(value, (int, float)):
        return bool(value)
    text = str(value).strip().lower()
    if text in ("1", "true", "yes", "on"):
        return True
    if text in ("0", "false", "no", "off", ""):
        return False
    return default


def _as_float(value: Any, default: float) -> float:
    try:
        return float(value)
    except (TypeError, ValueError):
        return float(default)


def _clamp_slider(key: str, value: Any) -> float:
    spec = _SLIDER_BY_KEY[key]
    lo = float(spec["from_"])
    hi = float(spec["to"])
    default = float(spec["default"])
    n = _as_float(value, default)
    n = max(lo, min(hi, n))
    decimals = int(spec.get("decimals") or 0)
    if decimals <= 0:
        return float(int(round(n)))
    return round(n, decimals)


def clamp_sharpen(value) -> int:
    """Normalize legacy sharpen strength to 0..100 (0 = off)."""
    try:
        n = int(round(float(value or 0)))
    except (TypeError, ValueError):
        return 0
    return max(0, min(100, n))


def _legacy_radius_for_strength(strength: int) -> float:
    """Old sharpen mapped radius from strength (1.0..1.6). Keep that on migrate."""
    s = clamp_sharpen(strength)
    radius = 1.0 + 0.6 * (s / 100.0)
    return _clamp_slider("sharpen_radius", radius)


def normalize_post_process(
    raw: Any = None,
    *,
    legacy_sharpen: Any = None,
    legacy_enabled: Any = None,
    legacy_amount: Any = None,
) -> dict[str, Any]:
    """Sanitize a post_process dict; fall back to legacy sharpen keys.

    Unknown keys are dropped. ``raw`` wins when it is a dict. Otherwise a
    preset ``sharpen`` value, then session enabled/amount prefs, are migrated.
    """
    out = default_post_process()
    if isinstance(raw, PostProcessSettings):
        raw = raw.to_dict()
    if isinstance(raw, dict):
        if "enabled" in raw:
            out["enabled"] = _as_bool(raw.get("enabled"), False)
        for key in _SLIDER_BY_KEY:
            if key in raw:
                out[key] = _clamp_slider(key, raw.get(key))
        return out

    sharpen = None
    if legacy_sharpen is not None:
        sharpen = clamp_sharpen(legacy_sharpen)
        out["enabled"] = sharpen > 0
        if sharpen > 0:
            out["sharpen_strength"] = float(sharpen)
            out["sharpen_radius"] = _legacy_radius_for_strength(sharpen)
        return out

    if legacy_enabled is not None or legacy_amount is not None:
        enabled = _as_bool(legacy_enabled, False)
        amount = clamp_sharpen(
            legacy_amount if legacy_amount is not None else _DEFAULT_SHARPEN_STRENGTH
        )
        if amount <= 0:
            amount = int(_DEFAULT_SHARPEN_STRENGTH)
        out["enabled"] = enabled
        out["sharpen_strength"] = float(max(1, amount) if amount else _DEFAULT_SHARPEN_STRENGTH)
        if enabled and amount > 0:
            out["sharpen_radius"] = _legacy_radius_for_strength(amount)
        return out

    return out


def post_process_from_mapping(src: Any) -> dict[str, Any]:
    """Read post_process from a preset / options / job dict, with sharpen fallback."""
    if isinstance(src, PostProcessSettings):
        return src.to_dict()
    if not isinstance(src, dict):
        return normalize_post_process(src)
    if isinstance(src.get("post_process"), (dict, PostProcessSettings)):
        return normalize_post_process(src.get("post_process"))
    if "enabled" in src or any(key in src for key in _SLIDER_BY_KEY):
        return normalize_post_process(src)
    return normalize_post_process(None, legacy_sharpen=src.get("sharpen"))


def post_process_from_controller(controller: Any | None) -> dict[str, Any]:
    """Session defaults from the main window (new dict, else legacy sharpen attrs)."""
    if controller is None:
        return default_post_process()
    raw = getattr(controller, "spandrel_post_process", None)
    if isinstance(raw, (dict, PostProcessSettings)):
        return normalize_post_process(raw)
    return normalize_post_process(
        None,
        legacy_enabled=getattr(controller, "spandrel_sharpen_enabled", False),
        legacy_amount=getattr(controller, "spandrel_sharpen_amount", _DEFAULT_SHARPEN_STRENGTH),
    )


def post_process_from_settings(settings: dict[str, Any] | None) -> dict[str, Any]:
    """Load from preferences JSON, migrating ``spandrel_sharpen_*`` when needed."""
    data = settings if isinstance(settings, dict) else {}
    raw = data.get("spandrel_post_process")
    if isinstance(raw, dict):
        return normalize_post_process(raw)
    return normalize_post_process(
        None,
        legacy_enabled=data.get("spandrel_sharpen_enabled", False),
        legacy_amount=data.get("spandrel_sharpen_amount", _DEFAULT_SHARPEN_STRENGTH),
    )


def legacy_sharpen_value(settings: Any) -> int:
    """Effective 0..100 sharpen for old ``sharpen`` fields (0 when disabled)."""
    pp = post_process_from_mapping(settings) if not _looks_like_pp(settings) else normalize_post_process(settings)
    if not pp.get("enabled"):
        return 0
    return clamp_sharpen(pp.get("sharpen_strength"))


def _looks_like_pp(settings: Any) -> bool:
    if isinstance(settings, PostProcessSettings):
        return True
    if not isinstance(settings, dict):
        return False
    return "enabled" in settings or any(key in settings for key in _SLIDER_BY_KEY)


def post_process_is_active(settings: Any) -> bool:
    pp = normalize_post_process(settings) if _looks_like_pp(settings) else post_process_from_mapping(settings)
    if not pp.get("enabled"):
        return False
    if float(pp.get("sharpen_strength") or 0) > 0:
        return True
    if float(pp.get("micro_contrast") or 0) > 0:
        return True
    if float(pp.get("skin_contrast") or 0) > 0:
        return True
    if float(pp.get("grain") or 0) > 0:
        return True
    return False


def post_process_equal(a: Any, b: Any) -> bool:
    left = normalize_post_process(a) if _looks_like_pp(a) else post_process_from_mapping(a)
    right = normalize_post_process(b) if _looks_like_pp(b) else post_process_from_mapping(b)
    if bool(left.get("enabled")) != bool(right.get("enabled")):
        return False
    for key in _SLIDER_BY_KEY:
        if abs(float(left.get(key) or 0) - float(right.get(key) or 0)) > 1e-6:
            return False
    return True


def format_slider_value(key: str, value: Any) -> str:
    spec = _SLIDER_BY_KEY.get(key) or {}
    decimals = int(spec.get("decimals") or 0)
    suffix = str(spec.get("suffix") or "")
    n = _clamp_slider(key, value) if key in _SLIDER_BY_KEY else _as_float(value, 0.0)
    if decimals <= 0:
        text = str(int(round(n)))
    else:
        text = f"{n:.{decimals}f}"
    return f"{text}{suffix}"


def format_post_process_bits(settings: Any) -> list[str]:
    """Short labels for job / preset / batch summaries. Empty when inactive."""
    pp = normalize_post_process(settings) if _looks_like_pp(settings) else post_process_from_mapping(settings)
    if not post_process_is_active(pp):
        return []
    bits: list[str] = []
    strength = float(pp.get("sharpen_strength") or 0)
    if strength > 0:
        bits.append(f"sharpen {int(round(strength))}%")
    micro = float(pp.get("micro_contrast") or 0)
    if micro > 0:
        bits.append(f"micro {micro:.2f}")
    skin = float(pp.get("skin_contrast") or 0)
    if skin > 0:
        bits.append(f"skin {skin:.2f}")
    grain = float(pp.get("grain") or 0)
    if grain > 0:
        bits.append(f"grain {grain:.2f}")
    return bits


def _split_alpha(image: Image.Image) -> tuple[Image.Image, Image.Image | None, str]:
    mode = image.mode
    if mode == "RGBA":
        return image.convert("RGB"), image.getchannel("A"), "RGBA"
    if mode == "LA":
        return image.convert("RGB"), image.getchannel("A"), "LA"
    if mode == "P" and "transparency" in image.info:
        rgba = image.convert("RGBA")
        return rgba.convert("RGB"), rgba.getchannel("A"), "RGBA"
    if mode == "L":
        return image.convert("RGB"), None, "L"
    if mode != "RGB":
        return image.convert("RGB"), None, "RGB"
    return image, None, "RGB"


def _restore_mode(
    rgb: Image.Image, alpha: Image.Image | None, mode: str
) -> Image.Image:
    if mode == "L":
        out = rgb.convert("L")
        return out
    if alpha is None:
        return rgb if rgb.mode == "RGB" else rgb.convert("RGB")
    if mode == "LA":
        out = rgb.convert("L").convert("LA")
        out.putalpha(alpha)
        return out
    out = rgb.convert("RGBA")
    out.putalpha(alpha)
    return out


def _soft_range(x, lo: float, hi: float, softness: float):
    import numpy as np

    soft = max(1e-3, float(softness))
    below = np.clip((x - (lo - soft)) / soft, 0.0, 1.0)
    above = np.clip(((hi + soft) - x) / soft, 0.0, 1.0)
    return below * above


def _fast_blur(y, sigma: float):
    """Gaussian blur; wide kernels downsample so 4K stays cheap."""
    import cv2

    sigma = float(sigma)
    if sigma <= 0.0:
        return y
    if sigma <= 3.0:
        return cv2.GaussianBlur(y, (0, 0), sigmaX=sigma, sigmaY=sigma)
    h, w = y.shape[:2]
    factor = 1
    while (sigma / factor) > 2.5 and min(h // factor, w // factor) >= 48:
        factor *= 2
    if factor <= 1:
        return cv2.GaussianBlur(y, (0, 0), sigmaX=sigma, sigmaY=sigma)
    small = cv2.resize(
        y,
        (max(1, w // factor), max(1, h // factor)),
        interpolation=cv2.INTER_AREA,
    )
    blurred = cv2.GaussianBlur(
        small, (0, 0), sigmaX=sigma / factor, sigmaY=sigma / factor
    )
    return cv2.resize(blurred, (w, h), interpolation=cv2.INTER_LINEAR)


def _usm_luma(
    y,
    *,
    sigma: float,
    gain: float,
    threshold: float = 0.0,
    halo_limit: float | None = None,
):
    import numpy as np

    if gain <= 0.0 or sigma <= 0.0:
        return y
    blur = _fast_blur(y, sigma)
    detail = y - blur
    if threshold > 0.0:
        # Soft gate: flat areas stay put, edges keep the boost.
        mag = np.abs(detail)
        gate = np.clip((mag - float(threshold)) / max(float(threshold), 1e-3), 0.0, 1.0)
        detail = detail * gate
    delta = float(gain) * detail
    if halo_limit is not None and halo_limit > 0.0:
        limit = float(halo_limit)
        delta = limit * np.tanh(delta / limit)
    return np.clip(y + delta, 0.0, 255.0)


def _skin_weight(ycrcb, y_luma=None):
    """Soft YCrCb skin-tone mask, feathered to hide hard edges."""
    import cv2
    import numpy as np

    h, w = ycrcb.shape[:2]
    # Build and feather on a small proxy, then upsample — chroma varies slowly.
    factor = 1
    while min(h // factor, w // factor) >= 160:
        factor *= 2
    if factor > 1:
        small = cv2.resize(
            ycrcb,
            (max(1, w // factor), max(1, h // factor)),
            interpolation=cv2.INTER_AREA,
        )
    else:
        small = ycrcb
    cr = small[:, :, 1].astype(np.float32)
    cb = small[:, :, 2].astype(np.float32)
    if y_luma is None:
        yy = small[:, :, 0].astype(np.float32)
    else:
        yy = cv2.resize(
            np.asarray(y_luma, dtype=np.float32),
            (small.shape[1], small.shape[0]),
            interpolation=cv2.INTER_AREA,
        )
    # Broad skin locus; softness feathers mixed pixels (hairline, lips, bg).
    mask = (
        _soft_range(cr, 133.0, 173.0, 10.0)
        * _soft_range(cb, 77.0, 127.0, 10.0)
        * _soft_range(yy, 40.0, 240.0, 18.0)
    )
    sigma = max(1.5, 0.004 * float(min(h, w)) / float(factor))
    mask = _fast_blur(mask.astype(np.float32), sigma)
    if factor > 1:
        mask = cv2.resize(mask, (w, h), interpolation=cv2.INTER_LINEAR)
    return np.clip(mask, 0.0, 1.0)


def _apply_luma_pipeline(rgb: Image.Image, pp: dict[str, Any]) -> Image.Image:
    import cv2
    import numpy as np

    arr = np.asarray(rgb.convert("RGB"))
    ycrcb = cv2.cvtColor(arr, cv2.COLOR_RGB2YCrCb)
    y = ycrcb[:, :, 0].astype(np.float32)
    h, w = y.shape[:2]
    short = float(min(h, w))

    micro = float(pp.get("micro_contrast") or 0.0)
    if micro > 0.0:
        # Wide radius, low gain, tanh halo clamp.
        sigma = max(6.0, 0.012 * short)
        y = _usm_luma(
            y,
            sigma=sigma,
            gain=0.28 * micro,
            threshold=0.0,
            halo_limit=10.0,
        )

    skin = float(pp.get("skin_contrast") or 0.0)
    if skin > 0.0:
        weight = _skin_weight(ycrcb, y)
        local = _usm_luma(
            y,
            sigma=max(1.6, 0.0025 * short),
            gain=0.40 * skin,
            threshold=1.0,
            halo_limit=8.0,
        )
        blend = np.clip(weight * skin, 0.0, 1.0)
        y = y * (1.0 - blend) + local * blend

    strength = float(pp.get("sharpen_strength") or 0.0)
    if strength > 0.0:
        radius = float(pp.get("sharpen_radius") or _DEFAULT_SHARPEN_RADIUS)
        y = _usm_luma(
            y,
            sigma=max(0.5, radius),
            gain=1.6 * (strength / 100.0),
            threshold=_SHARPEN_THRESHOLD,
            halo_limit=None,
        )

    grain = float(pp.get("grain") or 0.0)
    if grain > 0.0:
        seed = (_GRAIN_SEED + (int(h) << 16) + int(w)) & 0xFFFFFFFF
        rng = np.random.default_rng(seed)
        noise = rng.standard_normal(y.shape, dtype=np.float32) * np.float32(7.0 * grain)
        y = np.clip(y + noise, 0.0, 255.0)

    ycrcb[:, :, 0] = np.clip(np.rint(y), 0, 255).astype(np.uint8)
    out = cv2.cvtColor(ycrcb, cv2.COLOR_YCrCb2RGB)
    return Image.fromarray(np.ascontiguousarray(out), mode="RGB")


def apply_post_process(image: Image.Image, settings: Any = None) -> Image.Image:
    """Apply the shared luma post-process. No-op when disabled or all steps are 0.

    Used identically by Crop Preview (cached upscaled crop), Start, Favorites,
    and Batch Convert. Preserves alpha.
    """
    if image is None:
        return image
    pp = (
        normalize_post_process(settings)
        if _looks_like_pp(settings)
        else post_process_from_mapping(settings if isinstance(settings, dict) else {"post_process": settings})
    )
    if not post_process_is_active(pp):
        return image
    rgb, alpha, mode = _split_alpha(image)
    out_rgb = _apply_luma_pipeline(rgb, pp)
    return _restore_mode(out_rgb, alpha, mode)


def apply_post_sharpen(image: Image.Image, strength: int | float) -> Image.Image:
    """Legacy sharpen entry point — routes through the shared pipeline."""
    s = clamp_sharpen(strength)
    if s <= 0:
        return image
    return apply_post_process(
        image,
        {
            "enabled": True,
            "sharpen_strength": float(s),
            "sharpen_radius": _legacy_radius_for_strength(s),
            "micro_contrast": 0.0,
            "skin_contrast": 0.0,
            "grain": 0.0,
        },
    )
