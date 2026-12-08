#!/usr/bin/env python3
"""Builds ContextCon Presentation PDF, captures live Web UI screenshots via Playwright, and renders demo_walkthrough.mp4."""

from __future__ import annotations

import functools
import http.server
import pathlib
import subprocess
import threading
import time
from playwright.sync_api import sync_playwright


ROOT = pathlib.Path(__file__).resolve().parents[1]
PRES = ROOT / "presentation"
FRAMES = PRES / "frames"
PDF_OUT = PRES / "ContextCon_Memory_Blueprint_Meko.pdf"
MP4_OUT = PRES / "demo_walkthrough.mp4"


def render_frames_and_pdf() -> list[tuple[pathlib.Path, int]]:
  FRAMES.mkdir(parents=True, exist_ok=True)
  chrome = r"C:\Program Files\Google\Chrome\Application\chrome.exe"
  subprocess.run(
      [
          chrome,
          "--headless=new",
          "--disable-gpu",
          "--no-pdf-header-footer",
          f"--print-to-pdf={PDF_OUT}",
          (PRES / "slides.html").as_uri(),
      ],
      check=True,
  )

  # Start a local HTTP server for docs/ so Playwright loads live docs/data/demo_trace.json identically to GitHub Pages.
  handler = functools.partial(http.server.SimpleHTTPRequestHandler, directory=str(ROOT / "docs"))
  srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), handler)
  port = srv.server_address[1]
  t = threading.Thread(target=srv.serve_forever, daemon=True)
  t.start()

  storyboard: list[tuple[pathlib.Path, int]] = []
  try:
    with sync_playwright() as p:
      browser = p.chromium.launch(headless=True, executable_path=chrome)
      page = browser.new_page(viewport={"width": 1920, "height": 1080}, device_scale_factor=1)

      # 1. Capture individual slides 1..8 cleanly at 1920x1080
      page.goto((PRES / "slides.html").as_uri(), wait_until="networkidle")
      slides = page.locator("section.slide")
      count = slides.count()
      durations = [6, 8, 9, 8, 9, 8, 8, 7]
      for i in range(count):
        out_png = FRAMES / f"slide_{i+1:02d}.png"
        slides.nth(i).screenshot(path=str(out_png))
        storyboard.append((out_png, durations[i] if i < len(durations) else 7))

      # 2. Capture real Web Trace Explorer UI interacting with live .222 telemetry after Slide 5
      page.goto(f"http://127.0.0.1:{port}/index.html", wait_until="networkidle")
      page.wait_for_selector(".trace-step", timeout=10000)
      time.sleep(0.4)
      ui_step1 = FRAMES / "ui_trace_overview.png"
      page.screenshot(path=str(ui_step1))

      steps = page.locator(".trace-step")
      if steps.count() >= 9:
        steps.nth(8).click()  # Codex promote step
        time.sleep(0.3)
      ui_step2 = FRAMES / "ui_trace_promote.png"
      page.screenshot(path=str(ui_step2))

      browser.close()
  finally:
    srv.shutdown()
    srv.server_close()

  # Insert live Web UI walkthrough frames right after Slide 5 (Live ADLC Run)
  final_plan = storyboard[:5] + [(ui_step1, 6), (ui_step2, 6)] + storyboard[5:]
  return final_plan


def encode_mp4(plan: list[tuple[pathlib.Path, int]]) -> None:
  concat_file = FRAMES / "ffmpeg_inputs.txt"
  lines: list[str] = []
  for img_path, sec in plan:
    escaped = str(img_path).replace("\\", "/")
    lines.append(f"file '{escaped}'")
    lines.append(f"duration {sec}")
  # Repeat last frame per ffmpeg concat demuxer rule.
  lines.append(f"file '{str(plan[-1][0]).replace(chr(92), '/')}'")
  concat_file.write_text("\n".join(lines), encoding="utf-8")

  subprocess.run(
      [
          "ffmpeg",
          "-y",
          "-f",
          "concat",
          "-safe",
          "0",
          "-i",
          str(concat_file),
          "-vf",
          "fps=30,scale=1920:1080:force_original_aspect_ratio=decrease,pad=1920:1080:(ow-iw)/2:(oh-ih)/2,format=yuv420p",
          "-c:v",
          "libx264",
          "-crf",
          "18",
          "-movflags",
          "+faststart",
          str(MP4_OUT),
      ],
      check=True,
  )


def main() -> None:
  plan = render_frames_and_pdf()
  encode_mp4(plan)
  print("PDF:", PDF_OUT, PDF_OUT.stat().st_size, "bytes")
  print("MP4:", MP4_OUT, MP4_OUT.stat().st_size, "bytes")
  print("Total frames planned (sec):", sum(d for _, d in plan))


if __name__ == "__main__":
  main()
