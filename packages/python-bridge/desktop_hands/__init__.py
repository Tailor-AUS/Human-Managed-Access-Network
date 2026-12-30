"""Desktop Hands — .HMAN sovereign Windows desktop observation & safety-gated actuation extension.

Enforces all Five .HMAN Gates:
  1. Light Bulb Moment — activates only on deliberate member command; boots in dry_run.
  2. Member Control — local-first (loopback Ollama + local faster-whisper + WinRT OCR,
     RAM-only screenshots/audio, SQLite + hash-chained audit inside ~/.hman/);
     cloud escalation is explicitly opt-in (OFF by default).
  3. Extension of Thinking — terse first-person operator register.
  4. Reactive & Non-Invasive — never initiates uninvited; instant non-exclusive stop/release.
  5. Voice-Bound — verifies enrolled member voice via .HMAN Resemblyzer before
     transcribing/running spoken commands; unenrolled voices drop silently with zero transcript.
"""

__all__ = ["DesktopHandsService"]


def __getattr__(name: str):
    if name == "DesktopHandsService":
        from desktop_hands.service import DesktopHandsService

        return DesktopHandsService
    raise AttributeError(name)
