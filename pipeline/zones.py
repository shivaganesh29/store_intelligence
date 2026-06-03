"""Map a normalised foot-point to a named zone for a given camera."""
from __future__ import annotations

from .geometry import Point, point_in_polygon


class ZoneMap:
    def __init__(self, zones_by_cam: dict[str, list[dict]]):
        self._zones = zones_by_cam

    def zone_at(self, cam_id: str, pt: Point) -> tuple[str | None, str | None]:
        """Return (zone_name, sku_zone) for the first polygon containing pt."""
        for z in self._zones.get(cam_id, []):
            if point_in_polygon(pt, z["polygon"]):
                return z["name"], z.get("sku_zone")
        return None, None

    def zone_names(self, cam_id: str) -> list[str]:
        return [z["name"] for z in self._zones.get(cam_id, [])]
