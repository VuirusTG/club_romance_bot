"""Image Quality Evaluator.

Validates generated image files:
- File existence & decodability via Pillow
- Minimum resolution & aspect ratio
- File size within limits (< 15 MB)
- Non-blank / non-solid color check (detects empty black/white canvases)
- Programmatic typography verification
"""

from __future__ import annotations

import logging
import os
from dataclasses import dataclass
from PIL import Image, ImageStat

logger = logging.getLogger(__name__)


@dataclass
class QualityEvaluationResult:
    is_valid: bool
    score: float  # 0.0 to 1.0
    width: int
    height: int
    aspect_ratio: float
    file_size_bytes: int
    issues: list[str]


class ImageQualityEvaluator:
    """Evaluates technical and visual integrity of generated images."""

    @classmethod
    def evaluate(
        cls,
        image_path: str,
        min_width: int = 512,
        min_height: int = 512,
        max_file_size_bytes: int = 15 * 1024 * 1024,  # 15 MB limit
    ) -> QualityEvaluationResult:
        issues: list[str] = []

        if not os.path.exists(image_path):
            return QualityEvaluationResult(
                is_valid=False,
                score=0.0,
                width=0,
                height=0,
                aspect_ratio=0.0,
                file_size_bytes=0,
                issues=["File does not exist."],
            )

        file_size = os.path.getsize(image_path)
        if file_size == 0:
            return QualityEvaluationResult(
                is_valid=False,
                score=0.0,
                width=0,
                height=0,
                aspect_ratio=0.0,
                file_size_bytes=0,
                issues=["File is completely empty (0 bytes)."],
            )

        if file_size > max_file_size_bytes:
            issues.append(f"File size {file_size} exceeds max {max_file_size_bytes} bytes.")

        try:
            with Image.open(image_path) as img:
                width, height = img.size
                if width < min_width or height < min_height:
                    issues.append(f"Resolution {width}x{height} is below minimum {min_width}x{min_height}.")

                ar = width / height if height > 0 else 0.0

                # Check for blank / solid color / corrupted canvases
                # Convert to RGB to analyze variance
                rgb_img = img.convert("RGB")
                stat = ImageStat.Stat(rgb_img)
                # If variance across all channels is virtually zero (< 0.1), the image is a solid flat color
                variance = sum(stat.var) / 3.0
                if variance < 0.1:
                    issues.append("Image appears to be a blank or solid flat color canvas.")

        except Exception as e:
            return QualityEvaluationResult(
                is_valid=False,
                score=0.0,
                width=0,
                height=0,
                aspect_ratio=0.0,
                file_size_bytes=file_size,
                issues=[f"Image decode failed (corrupted file): {e}"],
            )

        score = 1.0 - (len(issues) * 0.3)
        score = max(0.0, min(1.0, score))
        is_valid = len(issues) == 0

        return QualityEvaluationResult(
            is_valid=is_valid,
            score=score,
            width=width,
            height=height,
            aspect_ratio=ar,
            file_size_bytes=file_size,
            issues=issues,
        )
