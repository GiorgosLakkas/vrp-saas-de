"""Generate a small, fictional connected street network near Munich.

Only for OSRM integration tests: coordinates are real-world positions but
roads are invented. No actual map data or public routing service is used.
"""
from pathlib import Path
import sys
import xml.etree.ElementTree as ET


def generate(path):
    root = ET.Element("osm", version="0.6", generator="RoutePilot-test")
    for y in range(5):
        for x in range(5):
            ET.SubElement(root, "node", id=str(1 + y * 5 + x),
                          lat=f"{48.131 + y * .002:.6f}",
                          lon=f"{11.578 + x * .002:.6f}", version="1")
    for index in range(10):
        way = ET.SubElement(root, "way", id=str(100 + index), version="1")
        ids = [1 + index * 5 + x for x in range(5)] if index < 5 else [
            1 + y * 5 + index - 5 for y in range(5)]
        for node in ids:
            ET.SubElement(way, "nd", ref=str(node))
        ET.SubElement(way, "tag", k="highway", v="residential")
        ET.SubElement(way, "tag", k="name", v=f"Fictional street {index}")
        if index == 0:
            ET.SubElement(way, "tag", k="oneway", v="yes")
    ET.ElementTree(root).write(path, encoding="utf-8", xml_declaration=True)


if __name__ == "__main__":
    generate(Path(sys.argv[1]))
