"""
CatJudge Server - Screen Recorder

Screen recording via ffmpeg.
"""

import logging
import os
import signal
import subprocess
import threading
import time
from typing import Optional

from ..config import DEFAULT_DISPLAY_WIDTH, DEFAULT_DISPLAY_HEIGHT

logger = logging.getLogger(__name__)


class ScreenRecorder:
    """Manages screen recording using ffmpeg."""

    def __init__(
        self,
        display: str,
        output_path: str,
        width: int = DEFAULT_DISPLAY_WIDTH,
        height: int = DEFAULT_DISPLAY_HEIGHT,
        framerate: int = 30
    ):
        self.display = display
        self.output_path = output_path
        self.width = width
        self.height = height
        self.framerate = framerate
        self.process: Optional[subprocess.Popen] = None
        self._lock = threading.Lock()

    def start(self) -> bool:
        """Start recording the screen."""
        with self._lock:
            if self.process is not None:
                logger.warning("Recording already in progress")
                return False

            try:
                os.makedirs(os.path.dirname(self.output_path), exist_ok=True)

                cmd = [
                    "ffmpeg",
                    "-y",  # Overwrite output
                    "-f", "x11grab",
                    "-video_size", f"{self.width}x{self.height}",
                    "-framerate", str(self.framerate),
                    "-i", self.display,
                    "-c:v", "libx264",
                    "-preset", "ultrafast",
                    "-pix_fmt", "yuv420p",
                    self.output_path
                ]

                self.process = subprocess.Popen(
                    cmd,
                    stdin=subprocess.PIPE,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    preexec_fn=os.setsid
                )

                time.sleep(0.5)

                if self.process.poll() is None:
                    logger.info(f"Recording started: {self.output_path}")
                    return True
                else:
                    logger.error("FFmpeg process terminated unexpectedly")
                    return False

            except Exception as e:
                logger.error(f"Failed to start recording: {e}")
                return False

    def stop(self) -> Optional[str]:
        """Stop recording and return the output path."""
        with self._lock:
            if self.process is None:
                return None

            try:
                # Send 'q' to ffmpeg to gracefully stop
                self.process.stdin.write(b'q')
                self.process.stdin.flush()
                self.process.wait(timeout=10)
            except Exception as e:
                logger.warning(f"Error stopping ffmpeg gracefully: {e}")
                try:
                    os.killpg(os.getpgid(self.process.pid), signal.SIGTERM)
                    self.process.wait(timeout=5)
                except:
                    try:
                        os.killpg(os.getpgid(self.process.pid), signal.SIGKILL)
                    except:
                        pass
            finally:
                self.process = None

            if os.path.exists(self.output_path):
                logger.info(f"Recording saved: {self.output_path}")
                return self.output_path
            return None

    def is_recording(self) -> bool:
        """Check if recording is in progress."""
        with self._lock:
            return self.process is not None and self.process.poll() is None
