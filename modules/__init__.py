"""
ML Modules для P&ID Pipeline.

Модули:
- yolo_detector: YOLO детекция узлов (Phase 2)
- (pipe_segmentation: U2-Net++ сегментация - Phase 3)
- (skeleton: скелетизация - Phase 3)
- (junction: классификация перекрёстков - Phase 4)
- (graph: построение графа - Phase 5)
"""

from . import pil_limits  # noqa: F401  потолок PIL на число пикселей (п. 51)
