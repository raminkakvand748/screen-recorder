# Third-Party Licenses

## FFmpeg

The standalone distribution includes `ffmpeg.exe`. The license obligations depend on the exact FFmpeg build and its enabled libraries.

The FFmpeg build currently used by this project includes the `libx264` encoder and is distributed under GPLv3. Include the full GPLv3 license text and comply with the corresponding source-code distribution/offer requirements for the exact binary you ship. Do not assume that linking to the generic FFmpeg download page alone satisfies those obligations.

- FFmpeg: https://ffmpeg.org/
- GPLv3: https://www.gnu.org/licenses/gpl-3.0.html
- FFmpeg download/build information: https://ffmpeg.org/download.html

## pywebrtc-audio

`pywebrtc-audio` is licensed under Apache License 2.0. Include its license and any required notices with redistributed binaries.

- Project: https://github.com/strands-labs/pywebrtc-audio
- License: https://www.apache.org/licenses/LICENSE-2.0

## Other dependencies

OpenCV, MSS, NumPy, SoundDevice, SoundCard, DXcam, Pillow, Colorama, comtypes, and cffi are third-party projects. Their respective licenses apply. Refer to the installed package metadata and upstream license files for the exact versions included in a build.
