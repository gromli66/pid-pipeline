"""
P&ID Graph Builder Module

Модуль для построения графа связности трубопроводов из P&ID схем.

Использование:
    python -m pid_graph_builder build --config config/default.yaml
    python -m pid_graph_builder build-single --equipment-mask ... --output ...
"""

__version__ = "1.0.0"
__author__ = "P&ID Team"

# Лимит PIL на число пикселей (п. 51): в процессе проекта потолок ставит
# `modules/__init__.py` (modules.pil_limits). Автономный CLI
# (`cd modules && python -m graph ...`) поднимает пакет `graph` верхнего уровня —
# `modules/__init__.py` не исполняется, и лист > 179 Мп падал бы
# DecompressionBombError в `load_binary_mask`. Здесь — тот же потолок
# (16000² = PDF_MAX_SIDE², ревью Fable R2) для этого пути.
try:
    from modules import pil_limits as _pil_limits  # noqa: F401
except ImportError:      # автономный CLI: пакета `modules` на пути нет
    from PIL import Image as _Image
    _Image.MAX_IMAGE_PIXELS = 16000 * 16000
