"""Publishes the Playwright browser into the LiveKit room as MetaMate's screen-share track.

Only the latest frame is kept (old frames are dropped), so lag never builds up.
"""
import asyncio
import io
import logging

from livekit import rtc
from PIL import Image

log = logging.getLogger("metamate.screen")
W, H, FPS = 1280, 720, 12


def _decode(jpeg: bytes) -> rtc.VideoFrame:
    img = Image.open(io.BytesIO(jpeg)).convert("RGBA")
    if img.size != (W, H):
        img = img.resize((W, H))
    return rtc.VideoFrame(W, H, rtc.VideoBufferType.RGBA, img.tobytes())


class ScreenPublisher:
    def __init__(self):
        self.source = rtc.VideoSource(W, H, is_screencast=True)
        self._latest: bytes | None = None
        self._task: asyncio.Task | None = None

    def push(self, jpeg: bytes) -> None:
        self._latest = jpeg

    async def publish(self, room: rtc.Room) -> None:
        track = rtc.LocalVideoTrack.create_video_track("metamate-screen", self.source)
        opts = rtc.TrackPublishOptions(
            source=rtc.TrackSource.SOURCE_SCREENSHARE,
            video_encoding=rtc.VideoEncoding(max_framerate=FPS, max_bitrate=2_500_000),
        )
        await room.local_participant.publish_track(track, opts)
        self._task = asyncio.create_task(self._loop())

    async def _loop(self) -> None:
        frame, shown = None, None
        while True:
            try:
                latest = self._latest
                if latest is not None and latest is not shown:
                    shown = latest
                    frame = await asyncio.to_thread(_decode, latest)
                if frame is not None:
                    self.source.capture_frame(frame)  # keep sending so late joiners get a picture
            except Exception as e:
                log.warning("screen frame error: %s", e)
            await asyncio.sleep(1 / FPS)

    def stop(self) -> None:
        if self._task:
            self._task.cancel()
