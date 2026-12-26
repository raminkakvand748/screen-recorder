"""Locating ffmpeg and building the record/compress command lines."""
import os
import shutil
import sys

import state


def find_ffmpeg():
    compiled_info = globals().get("__compiled__")
    if compiled_info is not None:
        base_path = getattr(
            compiled_info,
            "python_runtime_dir",
            None
        ) or getattr(compiled_info, "containing_dir", None)
    elif getattr(sys, "frozen", False):
        base_path = os.path.dirname(os.path.abspath(sys.executable))
    else:
        base_path = os.path.dirname(os.path.abspath(__file__))
    if not base_path:
        base_path = os.path.dirname(os.path.abspath(sys.argv[0]))
    bundled_ffmpeg = os.path.join(base_path, "ffmpeg.exe")
    if os.path.isfile(bundled_ffmpeg):
        return bundled_ffmpeg
    local = os.path.join(
        os.path.dirname(os.path.abspath(__file__)),
        "ffmpeg.exe"
    )
    if os.path.isfile(local):
        return local
    path = shutil.which("ffmpeg")
    if not path:
        raise FileNotFoundError(
            "ffmpeg not found. Please ensure 'ffmpeg.exe' "
            "is next to the application or available in PATH."
        )
    return path
def build_record_cmd(ffmpeg_path, out_path):
    libx264_ultrafast = [
        "-c:v", "libx264", "-preset", "ultrafast", "-crf", "23",
        "-pix_fmt", "yuv420p"
    ]
    if state.format in (".mp4", ".mkv", ".mov", ".ts"):
        vcodec = libx264_ultrafast
    elif state.format == ".avi":
        vcodec = ["-c:v", "mpeg4", "-qscale:v", "7", "-pix_fmt", "yuv420p"]
    elif state.format == ".flv":
        vcodec = libx264_ultrafast + ["-f", "flv"]
    elif state.format == ".webm":
        vcodec = ["-c:v", "libvpx-vp9", "-deadline", "realtime", "-cpu-used", "8",
                  "-b:v", "0", "-crf", "32", "-pix_fmt", "yuv420p"]
    elif state.format == ".wmv":
        vcodec = ["-c:v", "wmv2", "-qscale:v", "4", "-pix_fmt", "yuv420p", "-f", "asf"]
    else:
        raise ValueError(f"Unsupported format: {state.format}")
    return [
    ffmpeg_path, "-y", "-loglevel", "error",
    "-f", "rawvideo",
    "-pix_fmt", "bgr24",
    "-s", f"{state.output_width}x{state.output_height}",
    "-framerate", str(state.fps_output),
    "-i", "pipe:0",
    "-r", str(state.fps_output),
    "-fps_mode", "cfr",
    *vcodec,
    out_path,
    ]
def build_compress_cmd(ffmpeg_path, in_video, in_audio, out_path, has_audio):
    if state.format in (".mp4", ".mkv", ".mov", ".ts", ".flv"):
        vcodec = ["-c:v", "libx264", "-preset", "slow", "-crf", "30",
                  "-pix_fmt", "yuv420p"]
        acodec = ["-c:a", "aac", "-b:a", "96k"]
    elif state.format == ".avi":
        vcodec = ["-c:v", "mpeg4", "-qscale:v", "12", "-pix_fmt", "yuv420p"]
        acodec = ["-c:a", "pcm_s16le"]
    elif state.format == ".webm":
        vcodec = ["-c:v", "libvpx-vp9", "-deadline", "good", "-cpu-used", "2",
                  "-b:v", "0", "-crf", "42", "-pix_fmt", "yuv420p"]
        acodec = ["-c:a", "libopus", "-b:a", "64k"]
    elif state.format == ".wmv":
        vcodec = ["-c:v", "wmv2", "-qscale:v", "8", "-pix_fmt", "yuv420p"]
        acodec = ["-c:a", "wmav2", "-b:a", "96k"]
    else:
        return None
    cmd = [ffmpeg_path, "-y", "-loglevel", "error", "-i", in_video]
    if has_audio:
        cmd += [
            "-i", in_audio,
            "-map", "0:v:0", "-map", "1:a:0",
            *vcodec,
            "-af", "aresample=async=1:min_hard_comp=0.100:first_pts=0,apad",
            *acodec,
            "-shortest",
        ]
    else:
        cmd += vcodec
    cmd.append(out_path)
    return cmd