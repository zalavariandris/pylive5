from collections.abc import Callable, Iterator
from pathlib import Path
import cv2
import os
import base64
from io import BytesIO
import json
import mimetypes
import shutil
import tempfile
import time
import uuid
from urllib.parse import quote

import cv2
import requests
import numpy as np
from openai import OpenAI
from PIL import Image as PILImage

from vfxops.image.io import read_image, encode_png
from vfxops.image.file_sequence import FileSequence
from vfxops.image.filter import gaussian_blur
from vfxops.image.merge import merge_over
from vfxops.image.io_video import write_h264

import json
import os
import shutil
import subprocess
import tempfile
import time
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

import cv2
import numpy as np
import requests

from graphcook.engine.staged_observable_engine4 import (
    BaseOperator, ExecutionSession, Property, NodeId,
    action, operator_function, action
)
from graphcook.operators.paint_rasterizer import Stroke as PaintStroke, StrokeRenderer

type LazyClip = Callable[[int], np.ndarray]

from dataclasses import dataclass

import cv2
import numpy as np


class Paint(BaseOperator):
    """Render normalized strokes at the requested size, optionally over a clip."""

    width = Property(int, default=512)
    height = Property(int, default=512)
    strokes = Property(tuple, default=())
    bg = Property(default=None)

    def __init__(self, session: ExecutionSession, node: NodeId) -> None:
        super().__init__(session, node)
        self._renderer = StrokeRenderer()

    def __call__(
        self,
        width: int | Callable[[int], int] = 512,
        height: int | Callable[[int], int] = 512,
        strokes: tuple[PaintStroke, ...] | Callable[[int], tuple[PaintStroke, ...]] = (),
        bg: LazyClip | None = None,
        *,
        image: np.ndarray | LazyClip | None = None,  # Legacy documents only.
    ) -> LazyClip:
        def render(frame: int) -> np.ndarray:
            # GraphCook supplies connected inlets as frame processors.
            w = width(frame) if callable(width) else width
            h = height(frame) if callable(height) else height
            paths = strokes(frame) if callable(strokes) else strokes
            base = image(frame) if callable(image) else image
            layer = self._renderer.render(w, h, paths, base)
            if bg is None:
                return layer
            background = bg(frame)
            if background.dtype == np.uint8:
                background = background.astype(np.float32) / 255.0
            if background.shape[:2] != (h, w):
                background = cv2.resize(background, (w, h))
            return merge_over(layer, background, mix=1.0)

        return render

@operator_function
def MergeOver(A, B, mix:float=1.0):
    def render(frame:int):
        imgA = A(frame)
        imgB = B(frame)
        return merge_over(imgA, imgB, mix)
    return render


@dataclass
class Stroke:
    points: list[tuple[float, float]]

class AnnotateVideo(BaseOperator):
    source = Property()
    
    def __init__(self, session, node):
        super().__init__(session, node)
        
        self._strokes:list[Stroke] = [
            Stroke([
                (0.0,0.0),
                (20.0,200.0)
            ])
        ]
    
    def __call__(self, source):
        def render(frame: int):
            img = source(frame).copy()

            for stroke in self._strokes:
                if len(stroke.points) < 2:
                    continue

                points = np.rint(stroke.points).astype(np.int32)

                cv2.polylines(
                    img,
                    [points],
                    isClosed=False,
                    color=(1.0, 0.0, 0.0, 1.0),
                    thickness=3,
                )

            return img

        return render

@operator_function
def ConstantVideo(w:int=512, h:int=512):
    def render(frame:int):
        color = (1.0,0.0,0.3,1.0)
        img = np.zeros( (h, w, 4), dtype=np.float32 )
        img[:,:,:] = color
        return img
    return render


@operator_function
def Read(path: Path) -> LazyClip:
    # Loop the short demo sequence across the timeline.
    path = Path(path)
    if not path.is_absolute():
        for root in (Path.cwd(), *Path.cwd().parents):
            if (root / path).is_file():
                path = root / path
                break
            
    seq = FileSequence.from_single_frame(path)

    def render(frame: int) -> np.ndarray:
        index = seq.first + (frame - 1) % (seq.last - seq.first + 1)
        return read_image(seq.get_path(index))

    return render

@operator_function
def BlurVideo(source, radius:float):
    def render(frame):
        img = source(frame)
        blurred = gaussian_blur(img, radius)
        return blurred
    return render

@operator_function
def TimeOffset(source, offset:int=0):
    def render(frame:int):
        return source(frame+offset)
    return render

@operator_function
def TimeEcho(source, duration:int=2):
    def render(frame:int):
        images = [source(frame+i) for i in range(duration)]
        return np.mean(images, axis=0)
    return render


type Point2D = tuple[float, float]

@operator_function
def Transform(source: LazyClip, pos: Point2D = (0.0, 0.0)) -> LazyClip:
    """Translate the image center in normalized coordinates, with positive Y up."""
    x, y = pos

    def render(frame: int) -> np.ndarray:
        img = source(frame)
        if x == 0 and y == 0:
            return img

        h, w = img.shape[:2]
        matrix = np.float32([
            [1, 0,  x * w / 2],
            [0, 1, -y * h / 2],
        ])
        return cv2.warpAffine(
            img, matrix, (w, h),
            flags=cv2.INTER_CUBIC,
            borderMode=cv2.BORDER_CONSTANT,
            borderValue=0,
        )

    return render

@operator_function
def CornerPin(
    source,
    corners: tuple[Point2D, Point2D, Point2D, Point2D] = (
        (-1.0,  1.0),
        ( 1.0,  1.0),
        ( 1.0, -1.0),
        (-1.0, -1.0),
    ),
):
    def render(frame: int):
        img = source(frame)
        h, w = img.shape[:2]

        src_corners = np.float32([
            [0,     0],
            [w - 1, 0],
            [w - 1, h - 1],
            [0,     h - 1],
        ])

        # Convert normalized coordinates to image coordinates.
        dst_corners = np.array(corners, dtype=np.float32)
        dst_corners[:, 0] = (1 + dst_corners[:, 0]) * (w - 1) / 2
        dst_corners[:, 1] = (1 - dst_corners[:, 1]) * (h - 1) / 2

        matrix = cv2.getPerspectiveTransform(src_corners, dst_corners)

        return cv2.warpPerspective(
            img,
            matrix,
            (w, h),
            flags=cv2.INTER_CUBIC,
            borderMode=cv2.BORDER_CONSTANT,
            borderValue=0,
        )

    return render


class Tracker(BaseOperator):
    source = Property()
    tracks = Property(dict, default=None)

    def __call__(
        self,
        source: LazyClip,
        tracks: dict | None = None,
    ) -> LazyClip:
        saved_tracks = tracks or {}

        def render(frame: int) -> np.ndarray:
            image = source(frame)
            offset = saved_tracks.get(str(frame))
            if offset is None:
                return image
            dx, dy = offset
            return np.roll(image, (dy, dx), axis=(0, 1))

        return render

    @action
    def track_forward(
        self, *, source: LazyClip, tracks: dict | None = None,
    ) -> Iterator[int]:
        start = self.session.context()
        keys = dict(tracks or {})
        for frame in range(start, min(start + 10, 101)):
            height, width = source(frame).shape[:2]
            dx = round(width * (0.10 + 0.06 * np.sin(frame / 3)))
            dy = round(height * 0.06 * np.cos(frame / 3))
            keys[str(frame)] = [dx, dy]
            self.tracks = keys.copy()
            self.session.set_context(frame)
            yield frame

    def clear_tracks(self) -> None:
        self.tracks = {}


class WriteVideo(BaseOperator):
    source = Property()
    path = Property(Path)
    def __call__(
        self, source: LazyClip, path: Path|None=None, first: int = 1, last: int = 100,
    ) -> LazyClip:
        return source

    def write(self) -> bool:
        def writing(*, source: LazyClip, path: str, first: int, last: int) -> Iterator[int]:
            if "{frame" not in path or not path.lower().endswith(".png"):
                raise ValueError("Use a PNG path pattern, for example renders/frame.{frame:04d}.png")
            if last < first:
                raise ValueError("Last frame must not be before first frame")
            for frame in range(first, last + 1):
                destination = Path(path.format(frame=frame))
                destination.parent.mkdir(parents=True, exist_ok=True)
                destination.write_bytes(encode_png(source(frame)))
                yield frame

        return self.session.invoke_action(self.node, writing)


class WriteH246(BaseOperator):
    source = Property()
    output_path = Property(Path)
    first = Property(int)
    last = Property(int)
    fps = Property(float)
    def __call__(
        self,
        source,
        output_path: Path,
        first: int,
        last: int,
        fps:float=24
    ):
        def render(frame:int):
            return source(frame)
        return render
        
    def write(self):
        def writing(*, source: LazyClip, output_path: Path, first: int, last: int) -> Iterator[int]:
            if not str(output_path).lower().endswith(".mp4"):
                raise ValueError(f"{output_path} must end with `.mp4`")
                
            if last < first:
                raise ValueError("Invalid range. last frame is less then the first frame")
                
            with write_h264(output_path, 512,512, fps=30) as writer:
                for F in range(first, last+1):
                    img = source(F)
                    writer.write(img)
                    

        return self.session.invoke_action(self.node, writing)

type Image = np.ndarray
type Generator = Callable[[int], Image | None]

class GPT(BaseOperator):
    prompt = Property(str)
    output_path = Property(Path)
    
    MODEL = "gpt-image-2.6-flare"
    def __init__(self, session, node):
        super().__init__(session, node)
        self._generated:np.ndarray|None = None
        
    def _validate_output_path(self, output_path):
        if not output_path.parent.exists():
            raise ValueError(f"Folder does not exist: {output_path.parent}.")
            
        if output_path.is_dir():
            raise IsADirectoryError(
                f"Output path is a directory: {output_path}. "
                "Specify a PNG filename."
            )
        
        if output_path.suffix.lower() != ".png":
            raise ValueError("Output filename must have a .png extension.")
        
        if not output_path.parent.is_dir():
            raise FileNotFoundError(
                f"Folder does not exist: {output_path.parent}."
            )
        
        if not os.access(output_path.parent, os.W_OK):
            raise PermissionError(
                f"Folder is not writable: {output_path.parent}."
            )
        
        if output_path.exists() and not os.access(output_path, os.W_OK):
            raise PermissionError(
                f"File is not writable: {output_path}."
            )

    def generate(self) -> bool:
        return self.session.invoke_action(self.node, self._generate)

    def _generate(self, *, prompt: str, output_path: Path) -> bool:
        prompt = (prompt or "").strip()
        if not prompt.strip():
            raise ValueError("Prompt is empty.")
            
        if not output_path:
            raise ValueError("Specify an output filename.")
    
        output_path = Path(output_path).resolve()
        self._validate_output_path(output_path)

        # check permission
        import tempfile
        try:
            with tempfile.TemporaryFile(dir=output_path.parent):
                pass
        except OSError as error:
            error.add_note(
                "Select a writable output directory before generating."
            )
            raise
        

        api_key = os.getenv("OPENAI_API_KEY")
        if not api_key:
            raise RuntimeError("Missing API key! Set the OPENAI_API_KEY env variable.")

        client = OpenAI(api_key=api_key)

        response = client.images.generate(
            model=self.MODEL,
            prompt=prompt,
            size="1024x1024",
            output_format="png",
        )

        image_base64 = response.data[0].b64_json
        if not image_base64:
            raise RuntimeError("No image returned")

        image_bytes = base64.b64decode(image_base64)

        frame = self.session.context()
        #output_dir = Path("generated")
        #output_dir.mkdir(parents=True, exist_ok=True)

        #output_path = output_dir / f"{self.node}_{frame:04d}.png"
        output_path.write_bytes(image_bytes)
        # Discard the previous image and invalidate cached graph frames.
        self._generated = None
        # todo: consider using a dedicated method to invalidate cached output
        self.session.set_attribute(self.node, "output_path", output_path)
        
        print(f"GPT image saved to disk: {output_path}")
        return True

    def clear_generated(self) -> None:
        ...
        # self.session.set_attribute(self.node, "generated", None)
    
    def __call__(self, prompt: str, output_path: Path) -> Generator:
        def render(frame: int) -> Image | None:
            if self._generated is None:
                if output_path.is_file():
                    self._generated = read_image(output_path)
    
            return self._generated
    
        return render
        

class _KlingAPIError(RuntimeError):
    def __init__(
        self,
        http_status: int,
        code: int | None,
        message: str,
    ) -> None:
        self.http_status = http_status
        self.code = code
        super().__init__(
            f"Kling HTTP {http_status}, API code {code}: {message}"
        )


class KlingOmni3API(BaseOperator):
    base = Property()
    prompt = Property(str)
    output_path = Property(Path)
    refs = Property()
    first = Property(int)
    last = Property(int)

    MODEL = "kling-v3-omni"
    ENDPOINT = "https://api-singapore.klingai.com/v1/videos/omni-video"
    FPS = 30
    UPLOAD_LIFETIME = "1h"
    POLL_TIMEOUT = 1800
    POLL_INTERVAL = 5

    def __init__(self, session, node):
        super().__init__(session, node)
        self._capture: cv2.VideoCapture | None = None
        self._generated_path: Path | None = None

    @staticmethod
    def _upload(path: Path, lifetime: str = "1h") -> str:
        if lifetime not in {"1h", "12h", "24h", "72h"}:
            raise ValueError("Unsupported upload lifetime.")
        content_type = mimetypes.guess_type(path.name)[0] or "application/octet-stream"
        with path.open("rb") as file:
            response = requests.post(
                "https://litterbox.catbox.moe/resources/internals/api.php",
                headers={"User-Agent": "kgb-workflows/1.0 (temporary-file-upload)"},
                data={"reqtype": "fileupload", "time": lifetime},
                files={"fileToUpload": (path.name, file, content_type)},
                timeout=300,
                allow_redirects=False,
            )
        response.raise_for_status()
        url = response.text.strip()
        if not url.startswith("https://litter.catbox.moe/"):
            raise RuntimeError("Unexpected Litterbox upload response.")
        return url

    @staticmethod
    def _validate_output_path(path: Path) -> None:
        if path.is_dir():
            raise IsADirectoryError(f"Specify an MP4 filename, not a directory: {path}")
        if path.suffix.lower() != ".mp4":
            raise ValueError("Output filename must have an .mp4 extension.")
        if not path.parent.is_dir():
            raise FileNotFoundError(f"Folder does not exist: {path.parent}")
        if not os.access(path.parent, os.W_OK):
            raise PermissionError(f"Folder is not writable: {path.parent}")
        if path.exists() and not os.access(path, os.W_OK):
            raise PermissionError(f"File is not writable: {path}")

    @staticmethod
    def _response_data(response: requests.Response) -> dict:
        try:
            result = response.json()
        except ValueError as error:
            raise RuntimeError(
                f"Kling returned invalid JSON "
                f"(HTTP {response.status_code})."
            ) from error

        if not isinstance(result, dict):
            raise RuntimeError("Unexpected Kling response.")

        code = result.get("code")
        if not response.ok or response.is_redirect or code != 0:
            message = str(
                result.get("message") or "No error message supplied."
            )
            request_id = result.get("request_id")
            if request_id:
                message += f" [request_id={request_id}]"

            raise _KlingAPIError(
                http_status=response.status_code,
                code=code if isinstance(code, int) else None,
                message=message,
            )

        data = result.get("data")
        if not isinstance(data, dict):
            raise RuntimeError("Unexpected Kling task data.")

        return data

    @staticmethod
    def _read_job(path: Path) -> dict:
        raw = path.read_text(encoding="utf-8").strip()
        if len(raw) == 32 and all(c in "0123456789abcdefABCDEF" for c in raw):
            job = {"external_id": raw, "task_id": None}
        else:
            try:
                job = json.loads(raw)
            except ValueError:
                raise RuntimeError(f"Invalid Kling task file: {path}.") from None
        if (
            not isinstance(job, dict)
            or not isinstance(job.get("external_id"), str)
            or not job["external_id"]
            or any(c not in "0123456789abcdefABCDEF" for c in job["external_id"])
            or len(job["external_id"]) != 32
        ):
            raise RuntimeError(f"Invalid Kling task file: {path}. No new task was submitted.")
        task_id = job.get("task_id")
        if task_id is not None and (not isinstance(task_id, str) or not task_id):
            raise RuntimeError(f"Invalid Kling task ID in {path}.")
        return job

    @staticmethod
    def _write_job(path: Path, job: dict, *, reserve: bool = False) -> None:
        if reserve:
            with path.open("x", encoding="utf-8") as file:
                json.dump(job, file)
                file.flush()
                os.fsync(file.fileno())
            return
        with tempfile.TemporaryDirectory(dir=path.parent) as temp:
            temporary = Path(temp) / "job.json"
            with temporary.open("w", encoding="utf-8") as file:
                json.dump(job, file)
                file.flush()
                os.fsync(file.fileno())
            temporary.replace(path)

    @staticmethod
    def _validate_rgba(image: np.ndarray, frame: int) -> None:
        if (
            not isinstance(image, np.ndarray)
            or image.dtype != np.float32
            or image.ndim != 3
            or image.shape[2] != 4
            or min(image.shape[:2]) == 0
        ):
            raise ValueError(f"Expected a float32 RGBA image at frame {frame}.")
        if not np.isfinite(image).all():
            raise ValueError(f"Non-finite pixel values at frame {frame}.")

    def _write_source(self, path: Path, source: Generator, first: int, last: int) -> None:
        image = source(first)
        self._validate_rgba(image, first)
        height, width = image.shape[:2]
        if width % 2 or height % 2:
            raise ValueError("H.264 source dimensions must be even.")
        with write_h264(path, width, height, fps=self.FPS) as writer:
            writer.write(image)
            for frame in range(first + 1, last + 1):
                image = source(frame)
                self._validate_rgba(image, frame)
                if image.shape != (height, width, 4):
                    raise ValueError(f"Inconsistent source dimensions at frame {frame}.")
                writer.write(image)

    def _image_list(self, refs: Generator, first: int) -> list[dict]:
        image = refs(first)
        self._validate_rgba(image, first)
        height, width = image.shape[:2]
        if min(width, height) < 300 or not 0.4 <= width / height <= 2.5:
            raise ValueError(f"Unsupported Kling reference dimensions: {width}x{height}.")

        rgba = np.rint(np.clip(image, 0.0, 1.0) * 255.0).astype(np.uint8)
        bgra = cv2.cvtColor(rgba, cv2.COLOR_RGBA2BGRA)
        success, encoded = cv2.imencode(".png", bgra)
        if not success:
            raise RuntimeError("Could not encode the Kling reference image.")
        if encoded.nbytes > 10_000_000:
            raise ValueError("Kling reference PNG exceeds 10 MB. Resize the reference image.")

        image_base64 = base64.b64encode(encoded.tobytes()).decode("ascii")
        return [{"image_url": image_base64}]

    def generate(self) -> bool:
        output = self.session.attribute(self.node, "output_path")
        if not output:
            raise ValueError("Specify an output filename.")

        output_path = Path(output).resolve()
        action = (
            self._resume
            if output_path.with_suffix(".kling-task").exists()
            else self._generate
        )
        return self.session.invoke_action(self.node, action)

    def _resume(self, *, output_path: Path) -> bool:
        return self._generate(output_path=output_path)

    def _generate(
        self,
        *,
        output_path: Path,
        base: Generator | None = None,
        prompt: str = "",
        refs: Generator | None = None,
        first: int | None = None,
        last: int | None = None,
    ) -> bool:
        if not output_path:
            raise ValueError("Specify an output filename.")

        output_path = Path(output_path).resolve()
        self._validate_output_path(output_path)

        api_key = os.getenv("KLING_API_KEY", "").strip()
        if not api_key:
            raise RuntimeError("Set the KLING_API_KEY environment variable.")

        headers = {
            "Authorization": f"Bearer {api_key}",
            "Accept": "application/json",
        }
        job_path = output_path.with_suffix(".kling-task")

        if job_path.exists():
            job = self._read_job(job_path)
            print(f"Resuming existing Kling task: {job['external_id']}")
        else:
            prompt = (prompt or "").strip()
            if not prompt:
                raise ValueError("Prompt is empty.")

            if (
                not isinstance(first, int)
                or not isinstance(last, int)
                or last < first
            ):
                raise ValueError(
                    "Specify a valid inclusive first/last frame range."
                )

            if not callable(base):
                raise ValueError("Connect a valid base video input.")

            if not callable(refs):
                raise ValueError("Connect a valid reference image input.")

            images = self._image_list(refs, first)

            with tempfile.TemporaryDirectory(prefix="kling-source-") as temp:
                source_path = Path(temp) / "source.mp4"
                self._write_source(source_path, base, first, last)
                base_url = self._upload(source_path, self.UPLOAD_LIFETIME)

            job = {
                "external_id": uuid.uuid4().hex,
                "task_id": None,
            }
            payload = {
                "model_name": self.MODEL,
                "prompt": prompt,
                "mode": "pro",
                "image_list": images,
                "video_list": [
                    {
                        "video_url": base_url,
                        "refer_type": "base",
                        "keep_original_sound": "no",
                    }
                ],
                "external_task_id": job["external_id"],
            }

            try:
                self._write_job(job_path, job, reserve=True)
            except FileExistsError:
                raise RuntimeError(
                    "Another Generate reserved this output. "
                    "No duplicate submitted."
                ) from None

            try:
                response = requests.post(
                    self.ENDPOINT,
                    headers=headers,
                    json=payload,
                    timeout=60,
                    allow_redirects=False,
                )
                task = self._response_data(response)

                task_id = task.get("task_id")
                if not isinstance(task_id, str) or not task_id:
                    raise RuntimeError("Kling did not return a task ID.")

                job["task_id"] = task_id
                self._write_job(job_path, job)

            except (requests.RequestException, RuntimeError) as error:
                quota_rejected = (
                    isinstance(error, _KlingAPIError)
                    and error.http_status == 429
                    and error.code == 1102
                )
                if quota_rejected:
                    job_path.unlink(missing_ok=True)
                    raise RuntimeError(
                        f"Kling submission rejected: {error}. "
                        "Local reservation cleared. "
                        "Check your Kling API resource pack before generating again."
                    ) from error

                # Preserve the reservation when acceptance remains uncertain.
                raise RuntimeError(
                    f"Kling submission not confirmed "
                    f"({type(error).__name__}: {error}). "
                    f"Reservation retained: {job_path}. "
                    "Check the existing task before retrying."
                ) from error

            print(f"Kling task submitted: {job['task_id']}")

        deadline = time.monotonic() + self.POLL_TIMEOUT

        while time.monotonic() < deadline:
            lookup = quote(
                job.get("task_id") or job["external_id"],
                safe="",
            )
            response = requests.get(
                f"{self.ENDPOINT}/{lookup}",
                headers=headers,
                timeout=60,
                allow_redirects=False,
            )
            task = self._response_data(response)

            if job.get("task_id") and task.get("task_id") != job["task_id"]:
                raise RuntimeError(
                    "Kling returned a different task; reservation retained."
                )

            if not job.get("task_id"):
                returned_id = (
                    task.get("task_info") or {}
                ).get("external_task_id")

                if returned_id and returned_id != job["external_id"]:
                    raise RuntimeError(
                        "Kling returned a different external task ID."
                    )

                task_id = task.get("task_id")
                if not isinstance(task_id, str) or not task_id:
                    raise RuntimeError(
                        "Kling returned no task ID; reservation retained."
                    )

                job["task_id"] = task_id
                self._write_job(job_path, job)

            status = task.get("task_status")
            print(f"Kling status: {status}")

            if status == "succeed":
                break

            if status == "failed":
                job_path.unlink(missing_ok=True)
                raise RuntimeError(
                    f"Kling generation failed: "
                    f"{task.get('task_status_msg', '')}"
                )

            if status not in {"submitted", "processing"}:
                raise RuntimeError(
                    f"Unknown Kling status: {status}. Reservation retained."
                )

            time.sleep(self.POLL_INTERVAL)
        else:
            raise TimeoutError(
                "Kling timed out. Run Generate again to resume the same task."
            )

        video_url = task["task_result"]["videos"][0]["url"]
        if not isinstance(video_url, str) or not video_url.startswith("https://"):
            raise RuntimeError("Unexpected Kling video download URL.")

        with tempfile.TemporaryDirectory(dir=output_path.parent) as temp:
            temp_path = Path(temp) / "generated.mp4"

            with requests.get(
                video_url,
                stream=True,
                timeout=60,
            ) as response:
                response.raise_for_status()
                with temp_path.open("wb") as file:
                    shutil.copyfileobj(response.raw, file)

            capture = cv2.VideoCapture(str(temp_path))
            try:
                success, _ = capture.read()
                if not success:
                    raise RuntimeError(
                        "Downloaded Kling video cannot be decoded."
                    )
            finally:
                capture.release()

            self.clear_generated()
            temp_path.replace(output_path)

        job_path.unlink(missing_ok=True)

        # Invalidate this node and downstream previews after saving.
        self.session.set_attribute(self.node, "output_path", output_path)

        print(f"Kling video saved to disk: {output_path}")
        return True

    def clear_generated(self) -> None:
        if self._capture is not None:
            self._capture.release()
        self._capture = None
        self._generated_path = None

    def __call__(
        self,
        base: Generator,
        prompt: str,
        output_path: Path,
        refs: Generator,
        first: int,
        last: int,
    ) -> Generator:
        path = Path(output_path).resolve() if output_path else None

        def render(frame: int) -> Image | None:
            if path != self._generated_path:
                self.clear_generated()

            if path is None or not path.is_file():
                self.clear_generated()
                return base(frame)

            if frame < first or frame > last:
                return base(frame)

            if self._capture is None:
                self._capture = cv2.VideoCapture(str(path))
                if not self._capture.isOpened():
                    self.clear_generated()
                    raise RuntimeError(f"Cannot open video: {path}")
                self._generated_path = path

            self._capture.set(cv2.CAP_PROP_POS_FRAMES, frame - first)
            success, image = self._capture.read()
            if not success:
                return None

            return cv2.cvtColor(image, cv2.COLOR_BGR2RGBA).astype(np.float32) / 255.0

        return render
        


DEFAULT_MODEL = "kling-video-v3_0_omni"


class _KlingCLIError(RuntimeError):
    def __init__(self, message: str, *, rejected: bool = False) -> None:
        super().__init__(message)
        self.rejected = rejected


class KlingOmni3CLI(BaseOperator):
    """Use a connected video and reference image to generate a Kling Omni video.

    Requirements:
        Install Node.js and npm, then the official Kling CLI for your region::

            npm install -g @klingai/cli-global
            kling login
            kling who_am_i
            kling account

        China-site accounts use @klingai/cli-cn instead. Install only the package
        for your account's region. CLI 0.5.1 requires Node.js 18.17+ on the 18.x
        branch, or Node.js 20.3+. Restart GraphCook after changing PATH, or set
        cli_path to the installed kling executable/shim or its JavaScript entry.

        Login is a one-time browser OAuth flow, repeated when authorization
        expires. The operator uses that saved login; it does not use KLING_API_KEY.
        Kling CLI uses eligible paid Personal-workspace web credits. Bonus credits
        and Team-workspace benefits are currently excluded (December 2026).
        See https://kling.ai/app/mcp/guide for current account restrictions.

    Runtime:
        The node calls the CLI directly with subprocess, without an AI assistant,
        agent, or skill at runtime. CLI handles authentication and media uploads.
        Python exports the source/reference, polls the CLI, downloads the result,
        and refreshes the preview. Errors propagate to GraphCook's inspector.

        Connect base and refs to frame generators returning float32 RGBA arrays.
        The inclusive first/last range is exported at 30 fps; 90 frames is three
        seconds. The selected model must be listed under omni_ref_video in
        who_am_i. Model input limits are also checked by the CLI.

        Generate resumes an existing .kling-cli-task.json sidecar. A submission
        with an uncertain outcome is retained, preventing an automatic duplicate.
        If its generation_id is null, check Kling's task history and reconcile
        that file before submitting again. Clear Generated releases only the
        local preview cache; it does not delete the video or cancel a remote task.

    Script registration:
        Imported operators must be listed in the script's __all__, or exposed
        through a locally defined subclass so automatic discovery can find it::

            from graphcook.operators.kling_omni_cli import KlingOmniCLIOperator

            class KlingOmniCLI(KlingOmniCLIOperator):
                pass
    """

    base = Property()
    prompt = Property(str, default="")
    output_path = Property(Path)
    refs = Property()
    first = Property(int, default=1)
    last = Property(int, default=90)
    model = Property(str, default=DEFAULT_MODEL)
    cli_path = Property(str, default="kling")

    FPS = 30
    COMMAND_TIMEOUT = 300
    POLL_TIMEOUT = 1800
    POLL_INTERVAL = 5

    def __init__(self, session: ExecutionSession, node: NodeId) -> None:
        super().__init__(session, node)
        self._capture: cv2.VideoCapture | None = None
        self._generated_path: Path | None = None
        self._generated_fps = float(self.FPS)

    @staticmethod
    def _cli_command(cli_path: str) -> list[str]:
        """Resolve npm's Windows shim without passing prompts through cmd.exe."""
        found = shutil.which(cli_path)
        if found is None and Path(cli_path).expanduser().is_file():
            found = str(Path(cli_path).expanduser().resolve())
        if found is None and cli_path == "kling" and os.name == "nt":
            appdata = os.getenv("APPDATA")
            fallback = Path(appdata) / "npm" / "kling.cmd" if appdata else None
            if fallback is not None and fallback.is_file():
                found = str(fallback)
        if found is None:
            raise FileNotFoundError(
                "Kling CLI not found. Install Node.js and the official Kling CLI, "
                "run 'kling login', then restart GraphCook or set cli_path."
            )

        executable = Path(found).resolve()
        if executable.suffix.lower() in {".cmd", ".bat", ".ps1"}:
            shim = executable.read_text(encoding="utf-8").replace("\\", "/")
            packages = [
                name for name in ("cli-global", "cli-cn")
                if f"@klingai/{name}/" in shim
            ]
            if len(packages) != 1:
                raise RuntimeError("cli_path must point to the official Kling CLI.")
            package = executable.parent / "node_modules" / "@klingai" / packages[0]
            metadata = json.loads((package / "package.json").read_text(encoding="utf-8"))
            entry = metadata["bin"]
            if isinstance(entry, dict):
                entry = entry["kling"]
            executable = (package / entry).resolve()

        if executable.suffix.lower() in {".js", ".mjs", ".cjs"}:
            node = shutil.which("node")
            if node is None:
                raise FileNotFoundError("Node.js is required to run the Kling CLI.")
            if not executable.is_file():
                raise FileNotFoundError(f"Kling CLI entry point not found: {executable}")
            return [node, str(executable)]
        return [str(executable)]

    @staticmethod
    def _run_cli(command: list[str], args: list[str], *, timeout: float = 60) -> dict[str, Any]:
        try:
            result = subprocess.run(
                [*command, *args, "--quiet"],
                stdin=subprocess.DEVNULL,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                shell=False,
                timeout=timeout,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
        except subprocess.TimeoutExpired as error:
            raise _KlingCLIError(f"Kling CLI {args[0]} timed out after {timeout:g}s.") from error

        try:
            envelope = json.loads(result.stdout)
        except ValueError as error:
            details = result.stderr.strip() or "No JSON response was returned."
            raise _KlingCLIError(f"Kling CLI {args[0]}: {details}") from error
        if not isinstance(envelope, dict):
            raise _KlingCLIError("Kling CLI returned an invalid response envelope.")

        body = envelope.get("body")
        if result.returncode != 0 or envelope.get("ok") is not True:
            details = body if isinstance(body, str) else json.dumps(body, ensure_ascii=False)
            details = f"{details}\n{result.stderr.strip()}".strip()
            # Only explicit account rejections are safe to discard automatically.
            rejected = any(code in details for code in (
                "TASK.PointNotEnough",
                "AUTH.MembershipNeed",
                "enable_audio cannot be true when video_1 is provided",
            ))
            raise _KlingCLIError(f"Kling CLI {args[0]} failed: {details}", rejected=rejected)
        if not isinstance(body, dict):
            raise _KlingCLIError("Kling CLI returned an invalid result body.")
        return body

    def _check_model(self, command: list[str], model: str) -> None:
        identity = self._run_cli(command, ["who_am_i"])
        models = identity.get("availableModels", {}).get("omni_ref_video", [])
        if isinstance(models, dict):
            models = models.get("models", [])
        available = [
            entry["model"] for entry in models
            if isinstance(entry, dict) and isinstance(entry.get("model"), str)
        ]
        if model not in available:
            raise ValueError(
                f"Omni model {model!r} is not available for this CLI account. "
                f"Available models: {', '.join(available) or '(none)'}. Set the model inlet."
            )

    @staticmethod
    def _output_path(value: Path) -> Path:
        if not value:
            raise ValueError("Specify an output filename.")
        path = Path(value).expanduser().resolve()
        if path.is_dir() or path.suffix.lower() != ".mp4":
            raise ValueError("Output must be an MP4 filename.")
        if not path.parent.is_dir():
            raise FileNotFoundError(f"Output folder does not exist: {path.parent}")
        if not os.access(path.parent, os.W_OK) or (path.exists() and not os.access(path, os.W_OK)):
            raise PermissionError(f"Output is not writable: {path}")
        return path

    @staticmethod
    def _job_path(output_path: Path) -> Path:
        return output_path.with_suffix(".kling-cli-task.json")

    @staticmethod
    def _write_job(path: Path, job: dict[str, Any], *, reserve: bool = False) -> None:
        if reserve:
            with path.open("x", encoding="utf-8") as file:
                json.dump(job, file, indent=2)
                file.flush()
                os.fsync(file.fileno())
            return
        with tempfile.TemporaryDirectory(dir=path.parent) as temp:
            temporary = Path(temp) / "job.json"
            with temporary.open("w", encoding="utf-8") as file:
                json.dump(job, file, indent=2)
                file.flush()
                os.fsync(file.fileno())
            temporary.replace(path)

    @staticmethod
    def _read_job(path: Path) -> dict[str, Any]:
        job = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(job, dict) or job.get("version") != 1:
            raise ValueError(f"Invalid Kling CLI task file: {path}")
        generation_id = job.get("generation_id")
        if not isinstance(generation_id, str) or not generation_id.strip():
            raise RuntimeError(
                f"Previous CLI submission has no confirmed generation ID. "
                f"Check Kling's task history and reconcile {path} before retrying. "
                "No new generation was submitted."
            )
        return job

    @staticmethod
    def _validate_image(image: np.ndarray | None, frame: int) -> np.ndarray:
        if (
            not isinstance(image, np.ndarray)
            or image.dtype != np.float32
            or image.ndim != 3
            or image.shape[2] != 4
            or min(image.shape[:2]) == 0
            or not np.isfinite(image).all()
        ):
            raise ValueError(f"Expected a finite float32 RGBA image at frame {frame}.")
        return image

    def _write_source(self, path: Path, source: LazyClip, first: int, last: int) -> None:
        image = self._validate_image(source(first), first)
        height, width = image.shape[:2]
        if width % 2 or height % 2:
            raise ValueError("Source dimensions must be even for H.264 encoding.")
        with write_h264(path, width, height, fps=self.FPS) as writer:
            writer.write(image)
            for frame in range(first + 1, last + 1):
                image = self._validate_image(source(frame), frame)
                if image.shape != (height, width, 4):
                    raise ValueError(f"Source dimensions changed at frame {frame}.")
                writer.write(image)

    def check_cli(self) -> bool:
        """Check login and model availability without submitting a generation."""
        return self.session.invoke_action(self.node, self._check_cli)

    def _check_cli(self, *, cli_path: str = "kling", model: str = DEFAULT_MODEL) -> Iterator[str]:
        self._check_model(self._cli_command(cli_path), model)
        yield f"Kling CLI is ready. Model: {model}"

    def generate(self) -> bool:
        output = self._output_path(self.session.attribute(self.node, "output_path"))
        action = self._resume if self._job_path(output).exists() else self._generate
        return self.session.invoke_action(self.node, action)

    def _generate(
        self, *, base: LazyClip, prompt: str, output_path: Path, refs: LazyClip,
        first: int = 1, last: int = 90, model: str = DEFAULT_MODEL, cli_path: str = "kling",
    ) -> Iterator[str]:
        output_path = self._output_path(output_path)
        job_path = self._job_path(output_path)
        command = self._cli_command(cli_path)
        if job_path.exists():
            yield from self._poll(command, output_path)
            return
        if not prompt.strip():
            raise ValueError("Prompt is empty.")
        if type(first) is not int or type(last) is not int or last < first:
            raise ValueError("Specify a valid inclusive first/last frame range.")
        if (last - first + 1) / self.FPS < 3:
            raise ValueError("Source video must be at least 3 seconds: use at least 90 frames at 30 fps.")
        if not callable(base) or not callable(refs):
            raise ValueError("Connect both the base video and reference image inputs.")

        self._check_model(command, model)
        yield f"Preparing inputs for {model}"
        with tempfile.TemporaryDirectory(prefix="kling-cli-") as temp:
            source_path = Path(temp) / "source.mp4"
            reference_path = Path(temp) / "reference.png"
            reference = self._validate_image(refs(first), first)
            reference_path.write_bytes(encode_png(reference))
            self._write_source(source_path, base, first, last)
            yield "Uploading inputs and submitting to Kling"

            job = {"version": 1, "generation_id": None, "model": model}
            self._write_job(job_path, job, reserve=True)
            try:

                duration = round((last - first + 1) / self.FPS)

                result = self._run_cli(command, [
                    "omni_ref_video",
                    f"--model={model}",
                    f"--prompt={prompt}",
                    "--input", f"video_1={source_path}",
                    "--input", f"image_1={reference_path}",
                    "--aspect_ratio", "auto",
                    "--duration", str(duration),
                    "--resolution", "1080p",
                    "--prefer_multi_shots", "false",
                    "--enable_audio", "false",
                    "--keepOriginalSound", "false",
                    "--imageCount", "1",
                    "--poll=0",
                ], timeout=self.COMMAND_TIMEOUT)
                generation_id = result.get("generationId") or result.get("generation_id")
                if not isinstance(generation_id, str) or not generation_id.strip():
                    raise _KlingCLIError("Submission response contains no generation ID.")
            except (OSError, RuntimeError) as error:
                if isinstance(error, _KlingCLIError) and error.rejected:
                    job_path.unlink(missing_ok=True)
                    raise RuntimeError(f"Submission rejected; reservation cleared. {error}") from error
                raise RuntimeError(
                    f"Kling submission not confirmed. Reservation retained: {job_path}. {error}"
                ) from error

            print(f"Kling CLI generation ID: {generation_id}")
            job["generation_id"] = generation_id
            self._write_job(job_path, job)
            yield f"Submitted: {generation_id}"

        yield from self._poll(command, output_path)

    def _resume(self, *, output_path: Path, cli_path: str = "kling") -> Iterator[str]:
        yield from self._poll(self._cli_command(cli_path), self._output_path(output_path))

    def _poll(self, command: list[str], output_path: Path) -> Iterator[str]:
        job_path = self._job_path(output_path)
        generation_id = self._read_job(job_path)["generation_id"]
        deadline = time.monotonic() + self.POLL_TIMEOUT
        while time.monotonic() < deadline:
            task = self._run_cli(command, ["query_tasks", generation_id])
            returned_id = task.get("generationId") or task.get("generation_id")
            if returned_id is not None and returned_id != generation_id:
                raise RuntimeError("Kling returned a different generation; reservation retained.")
            status = str(task.get("status", "")).lower()
            if status in {"completed", "partial_completed", "succeed", "succeeded"}:
                break
            if status in {"failed", "cancelled", "canceled"}:
                job_path.unlink(missing_ok=True)
                raise RuntimeError(f"Kling generation {status}: {task.get('message', task)}")
            if status not in {"queuing", "queued", "running", "submitted", "processing", "pending"}:
                raise RuntimeError(f"Unknown Kling status {status!r}; reservation retained.")
            yield f"Kling: {status}"
            time.sleep(self.POLL_INTERVAL)
        else:
            raise TimeoutError("Kling is still running. Press Generate to resume the same task.")

        works = task.get("works", [])
        video_url = next((
            work.get("url") for work in works
            if isinstance(work, dict)
            and str(work.get("contentType", work.get("content_type", ""))).lower() == "video"
            and str(work.get("status", "")).lower() not in {"failed", "cancelled", "canceled"}
            and work.get("url")
        ), None)
        if not isinstance(video_url, str) or not video_url.startswith("https://"):
            raise RuntimeError("Completed Kling task has no HTTPS video URL; reservation retained.")
        yield "Downloading generated video"
        self._download_video(video_url, output_path)
        job_path.unlink(missing_ok=True)
        self.session.set_attribute(self.node, "output_path", output_path)
        yield f"Saved: {output_path}"

    def _download_video(self, url: str, output_path: Path) -> None:
        with tempfile.TemporaryDirectory(dir=output_path.parent) as temp:
            temporary = Path(temp) / "generated.mp4"
            with requests.get(url, stream=True, timeout=60) as response:
                response.raise_for_status()
                with temporary.open("wb") as file:
                    for chunk in response.iter_content(chunk_size=1024 * 1024):
                        file.write(chunk)
            capture = cv2.VideoCapture(str(temporary))
            try:
                success, _ = capture.read()
                if not success:
                    raise RuntimeError("Downloaded Kling video cannot be decoded.")
            finally:
                capture.release()
            self._clear_capture()
            temporary.replace(output_path)

    def _clear_capture(self) -> None:
        if self._capture is not None:
            self._capture.release()
        self._capture = None
        self._generated_path = None
        self._generated_fps = float(self.FPS)

    def clear_generated(self) -> bool:
        return self.session.invoke_action(self.node, self._clear_generated)

    def _clear_generated(self, *, output_path: Path) -> None:
        self._clear_capture()
        self.session.set_attribute(self.node, "output_path", output_path)

    def __call__(
        self, base: LazyClip, prompt: str, output_path: Path, refs: LazyClip,
        first: int = 1, last: int = 90, model: str = DEFAULT_MODEL, cli_path: str = "kling",
    ) -> LazyClip:
        path = Path(output_path).expanduser().resolve() if output_path else None

        def render(frame: int) -> np.ndarray | None:
            if path != self._generated_path or path is None or not path.is_file():
                self._clear_capture()
            if path is None or not path.is_file() or frame < first or frame > last:
                return base(frame)
            if self._capture is None:
                self._capture = cv2.VideoCapture(str(path))
                if not self._capture.isOpened():
                    self._clear_capture()
                    raise RuntimeError(f"Cannot open generated video: {path}")
                self._generated_path = path
                fps = self._capture.get(cv2.CAP_PROP_FPS)
                self._generated_fps = fps if np.isfinite(fps) and fps > 0 else float(self.FPS)
            position = round((frame - first) * self._generated_fps / self.FPS)
            self._capture.set(cv2.CAP_PROP_POS_FRAMES, position)
            success, image = self._capture.read()
            if not success:
                return None
            return cv2.cvtColor(image, cv2.COLOR_BGR2RGBA).astype(np.float32) / 255.0

        return render
