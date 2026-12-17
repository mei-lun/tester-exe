"""将一帧内的检测结果关联到短期目标 ID。"""

from dataclasses import dataclass
from itertools import count
import math


@dataclass
class Track:
    id: int
    detection: object
    missed: int = 0
    velocity: tuple[int, int] = (0, 0)


class Tracker:
    def __init__(self):
        self._ids = count(1)
        self.tracks = {}

    def update(self, detections, *, lost_frames=3):
        # 类别内全局按代价分配，一帧中至多一对一。临时未检出的轨迹不参与当前帧的决策。
        candidates = []
        by_category = {}
        for index, detection in enumerate(detections):
            by_category.setdefault(detection.category_id, []).append((index, detection))
        for track in self.tracks.values():
            old = track.detection
            ox, oy = old.center
            vx, vy = track.velocity
            span = min(track.missed + 1, 3)
            for index, current in by_category.get(old.category_id, ()):
                x, y = current.center
                size = max(old.bbox[2:])
                distance = math.hypot(x - ox, y - oy)
                if distance <= max(48, 2 * size) * span:
                    cost = math.hypot(x - ox - vx * span, y - oy - vy * span)
                    cost += abs(old.bbox[2] - current.bbox[2]) + abs(old.bbox[3] - current.bbox[3])
                    cost += track.missed * 12
                    candidates.append((cost, track.id, index))
        matched_ids, matched_detections = set(), set()
        for _, track_id, index in sorted(candidates):
            if track_id in matched_ids or index in matched_detections:
                continue
            track = self.tracks[track_id]
            detection = detections[index]
            ox, oy = track.detection.center
            x, y = detection.center
            elapsed = track.missed + 1
            track.velocity = ((x - ox) // elapsed, (y - oy) // elapsed)
            track.detection, track.missed = detection, 0
            matched_ids.add(track_id)
            matched_detections.add(index)
        for track_id in list(self.tracks.keys() - matched_ids):
            self.tracks[track_id].missed += 1
            if self.tracks[track_id].missed >= lost_frames:
                del self.tracks[track_id]
        for index, detection in enumerate(detections):
            if index not in matched_detections:
                track_id = next(self._ids)
                self.tracks[track_id] = Track(track_id, detection)

    def visible(self, category):
        return [track for track in self.tracks.values() if not track.missed and track.detection.category_id == category]
