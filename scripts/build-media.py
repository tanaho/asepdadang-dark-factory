#!/usr/bin/env python3
"""Build the presentation PDF and an evidence-led short demo video."""
from __future__ import annotations

import json
import os
import pathlib
import subprocess
import textwrap

from PIL import Image, ImageDraw, ImageFont
from reportlab.lib import colors
from reportlab.lib.pagesizes import landscape
from reportlab.lib.units import inch
from reportlab.pdfgen import canvas
import imageio_ffmpeg
from playwright.sync_api import sync_playwright


ROOT = pathlib.Path(__file__).resolve().parents[1]
TRANSCRIPT = ROOT / "room-cli-export.original.json"
PDF = ROOT / "presentasi.pdf"
VIDEO = ROOT / "demo.mp4"
WIDTH, HEIGHT, FPS = 1280, 720, 24
NAVY = (14, 24, 45)
PANEL = (27, 43, 69)
WHITE = (244, 247, 252)
MUTED = (168, 183, 205)
BLUE = (107, 167, 255)
GREEN = (104, 221, 175)


def font(size: int, bold: bool = False) -> ImageFont.FreeTypeFont:
    name = "DejaVuSans-Bold.ttf" if bold else "DejaVuSans.ttf"
    return ImageFont.truetype(f"/usr/share/fonts/truetype/dejavu/{name}", size)


def wrap_pixels(draw: ImageDraw.ImageDraw, text: str, face, width: int) -> list[str]:
    lines: list[str] = []
    current = ""
    for word in text.split():
        candidate = f"{current} {word}".strip()
        if current and draw.textlength(candidate, font=face) > width:
            lines.append(current)
            current = word
        else:
            current = candidate
    if current:
        lines.append(current)
    return lines


def background(title: str, subtitle: str = "") -> tuple[Image.Image, ImageDraw.ImageDraw]:
    image = Image.new("RGB", (WIDTH, HEIGHT), NAVY)
    draw = ImageDraw.Draw(image)
    draw.rounded_rectangle((56, 48, WIDTH - 56, HEIGHT - 48), 24, fill=PANEL)
    draw.text((96, 84), title, font=font(38, True), fill=WHITE)
    if subtitle:
        draw.text((98, 142), subtitle, font=font(19), fill=MUTED)
    return image, draw


def add_paragraph(draw, text: str, x: int, y: int, face, width: int,
                  fill=WHITE, line_gap=12, max_lines=10) -> int:
    lines = wrap_pixels(draw, text, face, width)[:max_lines]
    line_height = face.size + line_gap
    for line in lines:
        draw.text((x, y), line, font=face, fill=fill)
        y += line_height
    if len(wrap_pixels(draw, text, face, width)) > max_lines:
        draw.text((x, y), "… [excerpt]", font=face, fill=MUTED)
        y += line_height
    return y


def find_message(messages: list[dict], sender: str, needle: str) -> tuple[int, dict]:
    for index, message in enumerate(messages):
        if (message.get("message_type") == "text"
                and message.get("sender_name") == sender
                and needle.lower() in str(message.get("content", "")).lower()):
            return index, message
    raise ValueError(f"Recorded {sender} message not found: {needle}")


def create_pdf() -> None:
    page_width, page_height = landscape((13.333 * inch, 7.5 * inch))
    pdf = canvas.Canvas(str(PDF), pagesize=(page_width, page_height))
    slides = [
        ("Asep Dadang's Exposure Dark Factory",
         "Three distinct seats. Four cumulative services. Independent verification."),
        ("A clear delivery loop",
         "Planner writes the ordered plan and acceptance checks.\nBuilder implements one scoped step and records evidence.\nChecker independently runs the official isolated harness.\nA failure returns to Builder; release requires Checker PASS."),
        ("Four verified stages",
         "Stage 1: 8/8 checks\nStage 2: 12/12 checks\nStage 3: 6/6 checks\nStage 4: 6/6 checks\nHighest contiguous stage: 4\nAll checks were run cumulatively in isolated mode on the packaged folders."),
        ("A real failure, fixed before release",
         "A v4 export containing an acceptance and severity amendment initially failed import with HTTP 422.\nBuilder corrected the Stage 3 compatibility projection.\nThe focused roundtrip passed; Checker reran the isolated suite independently."),
        ("Usage evidence, stated honestly",
         "Configured harness: copilot-sdk. Model setting: default.\nThe official usage collector reads Claude Code and Codex session logs; it found zero supported sessions.\nToken totals and model spend for these seats are unavailable, not zero.\nStage wall-clock intervals are recorded in evidence.json."),
    ]
    for title, body in slides:
        pdf.setFillColor(colors.HexColor("#0e182d"))
        pdf.rect(0, 0, page_width, page_height, stroke=0, fill=1)
        pdf.setFillColor(colors.HexColor("#6ba7ff"))
        pdf.rect(0, page_height - 18, page_width, 18, stroke=0, fill=1)
        pdf.setFillColor(colors.white)
        pdf.setFont("Helvetica-Bold", 30)
        pdf.drawString(0.8 * inch, page_height - 1.25 * inch, title)
        pdf.setFillColor(colors.HexColor("#dce6f6"))
        pdf.setFont("Helvetica", 20)
        y = page_height - 2.15 * inch
        for paragraph in body.splitlines():
            lines = textwrap.wrap(paragraph, width=76) or [""]
            for line in lines:
                pdf.drawString(0.9 * inch, y, line)
                y -= 0.42 * inch
            y -= 0.18 * inch
        pdf.setFillColor(colors.HexColor("#a8b7cd"))
        pdf.setFont("Helvetica", 10)
        pdf.drawString(
            0.8 * inch, 0.45 * inch,
            "Room source: preserved full CLI transcript; normalized checker wrapper is not a Console download.",
        )
        pdf.showPage()
    pdf.save()


def room_scene(role: str, index: int, message: dict) -> Image.Image:
    timestamp = str(message.get("inserted_at", "")).replace("T", " ")
    timestamp = timestamp.replace("Z", " UTC")
    text = " ".join(str(message.get("content", "")).split())
    if len(text) > 560:
        text = text[:560].rsplit(" ", 1)[0] + " … [message excerpt]"
    image, draw = background(f"ROOM REPLAY · {role}", timestamp)
    y = 220
    y = add_paragraph(draw, text, 102, y, font(25), WIDTH - 204, max_lines=9)
    draw.text((102, HEIGHT - 116),
              f"Recorded message excerpt · preserved CLI export · message {index}",
              font=font(16), fill=MUTED)
    return image


def dashboard_scene() -> Image.Image:
    base = os.environ.get("EXPOSURE_DEMO_URL", "http://127.0.0.1:18080")
    screenshot = ROOT / ".stage4-dashboard.png"
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(headless=True)
        page = browser.new_page(viewport={"width": 1440, "height": 900}, device_scale_factor=1)
        response = page.goto(base + "/dashboard", wait_until="networkidle", timeout=20000)
        if response is None or response.status != 200:
            raise RuntimeError("Stage 4 dashboard did not return HTTP 200")
        demo_token = os.environ.get("EXPOSURE_DEMO_TOKEN")
        if demo_token:
            page.locator('[data-testid="dashboard-token"]').fill(demo_token)
            page.locator('[data-testid="dashboard-open"]').click()
            page.locator("#fleet:not([hidden])").wait_for(timeout=10000)
        page.screenshot(path=str(screenshot), full_page=True)
        browser.close()
    image, draw = background(
        "LIVE STAGE 4 SERVICE",
        "Real Docker container · /dashboard returned HTTP 200 · captured from the running service",
    )
    web = Image.open(screenshot).convert("RGB")
    web.thumbnail((WIDTH - 160, HEIGHT - 270))
    x = (WIDTH - web.width) // 2
    y = 205 + (HEIGHT - 245 - web.height) // 2
    image.paste(web, (x, y))
    screenshot.unlink(missing_ok=True)
    return image


def result_scene() -> Image.Image:
    image, draw = background("OFFICIAL ISOLATED HARNESS", "Packaged folders · cumulative checks")
    entries = [
        ("Stage 1", "8/8"),
        ("Stage 2", "12/12"),
        ("Stage 3", "6/6"),
        ("Stage 4", "6/6"),
    ]
    y = 225
    for label, score in entries:
        draw.text((125, y), label, font=font(30, True), fill=WHITE)
        draw.text((790, y), score, font=font(30, True), fill=GREEN)
        y += 72
    draw.text((125, y + 20), "Highest contiguous stage: 4", font=font(25, True), fill=BLUE)
    draw.text((102, HEIGHT - 116),
              "Source: official harness run on /workspaces/band-work/submission · isolated mode",
              font=font(15), fill=MUTED)
    return image


def write_video(frames: list[tuple[Image.Image, float]]) -> None:
    ffmpeg = imageio_ffmpeg.get_ffmpeg_exe()
    command = [
        ffmpeg, "-y", "-f", "rawvideo", "-pix_fmt", "rgb24", "-s",
        f"{WIDTH}x{HEIGHT}", "-r", str(FPS), "-i", "-", "-an", "-c:v",
        "libx264", "-preset", "medium", "-crf", "23", "-pix_fmt",
        "yuv420p", "-movflags", "+faststart", str(VIDEO),
    ]
    process = subprocess.Popen(command, stdin=subprocess.PIPE, stderr=subprocess.PIPE)
    try:
        assert process.stdin is not None
        for image, seconds in frames:
            image = image.convert("RGB").resize((WIDTH, HEIGHT))
            raw = image.tobytes()
            for _ in range(round(seconds * FPS)):
                process.stdin.write(raw)
        process.stdin.close()
        error = process.stderr.read() if process.stderr else b""
        result = process.wait()
        if result:
            raise RuntimeError(error.decode("utf-8", "replace")[-3000:])
    finally:
        if process.poll() is None:
            process.kill()


def main() -> None:
    if not TRANSCRIPT.is_file():
        raise FileNotFoundError(f"Required room transcript not found: {TRANSCRIPT}")
    document = json.loads(TRANSCRIPT.read_text(encoding="utf-8"))
    messages = document["messages"]
    planner = find_message(
        messages, "Planner",
        "Task #10 (Build and verify Exposure Stage 4): Exposure Stage 4 implementation plan",
    )
    builder = find_message(messages, "Builder", "Stage 4 starts from e5c8cf4")
    checker_candidates = [
        (i, m) for i, m in enumerate(messages)
        if m.get("message_type") == "text"
        and m.get("sender_name") == "Checker"
        and "independent recheck pass" in str(m.get("content", "")).lower()
    ]
    checker = checker_candidates[-1] if checker_candidates else find_message(
        messages, "Checker", "Stage 4 is independently verified PASS"
    )
    completed = find_message(
        messages, "Builder",
        "Stage 4 lulus verifikasi independen Checker dan sudah selesai",
    )
    frames = [
        (background(
            "DARK FACTORY · EXPOSURE",
            "Preserved full CLI transcript replay; Console download remains browser-only",
        )[0], 3.5),
        (room_scene("PLANNER HANDOFF", *planner), 5),
        (room_scene("BUILDER IMPLEMENTATION", *builder), 5),
        (dashboard_scene(), 7),
        (room_scene("CHECKER INDEPENDENT PASS", *checker), 5),
        (room_scene("BUILDER FINAL RESULT", *completed), 5),
        (result_scene(), 5),
    ]
    create_pdf()
    write_video(frames)
    print(f"PDF: {PDF} ({PDF.stat().st_size} bytes)")
    print(f"Video: {VIDEO} ({VIDEO.stat().st_size} bytes)")
    print("Video source: owner-supplied CLI transcript excerpts + live Docker dashboard + official harness output")


if __name__ == "__main__":
    main()
