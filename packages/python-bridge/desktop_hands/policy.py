"""Deterministic client-side safety, focus, and consequential-action policy engine.

Cannot be overridden by prompt injection inside screenshots or untrusted UI text.
Enforces:
- Protected-process / elevated-window UIPI yield-only boundaries (e.g. Bitdefender,
  Windows Security, UAC, Password Managers, Admin windows).
- Focus verification before typing or key presses.
- User-visible confirmation gates for send/submit/delete/pay/install/security actions.
- Mandatory fresh re-observation before submit/commit actions.
"""

from __future__ import annotations

from dataclasses import dataclass
from enum import Enum

from desktop_hands.actions import ActionKind, DesktopAction
from desktop_hands.config import SafetyConfig
from desktop_hands.executor import is_safe_launch_app


class PolicyVerdict(str, Enum):
    ALLOW = "allow"
    REQUIRE_CONFIRMATION = "require_confirmation"
    REQUIRE_REOBSERVE = "require_reobserve"
    BLOCK_AND_YIELD = "block_and_yield"


@dataclass(frozen=True)
class ForegroundContext:
    hwnd: int
    pid: int
    process_name: str
    window_title: str
    is_elevated: bool = False
    focused_control_name: str = ""
    focused_control_type: str = ""
    on_secure_desktop: bool = False


@dataclass(frozen=True)
class PolicyDecision:
    verdict: PolicyVerdict
    reason: str
    rule_id: str
    requires_release_holds: bool = False


_OBSERVATION_ONLY_ACTIONS = {
    ActionKind.REQUEST_HIGH_RES_CROP,
    ActionKind.ANNOTATE,
    ActionKind.WAIT,
    ActionKind.YIELD_TO_USER,
}

_TYPING_AND_KEY_ACTIONS = {
    ActionKind.TYPE_TEXT,
    ActionKind.KEY_PRESS,
    ActionKind.KEY_DOWN,
    ActionKind.HOTKEY,
}


class SafetyPolicyEngine:
    """Evaluates every DesktopAction before any OS input API is ever called."""

    def __init__(self, config: SafetyConfig | None = None) -> None:
        self.config = config or SafetyConfig()

    def evaluate(
        self,
        action: DesktopAction,
        fg: ForegroundContext,
        *,
        reobserved_since_last_mutation: bool = True,
        user_confirmed: bool = False,
    ) -> PolicyDecision:
        # 1. Pure observation / visual annotation / yield never injects input.
        if action.kind in _OBSERVATION_ONLY_ACTIONS:
            return PolicyDecision(
                verdict=PolicyVerdict.ALLOW,
                reason="Non-mutating observation or visual annotation action.",
                rule_id="non_mutating",
            )

        # 2. Model-side hard block always wins.
        if action.model_safety_decision == "blocked":
            return PolicyDecision(
                verdict=PolicyVerdict.BLOCK_AND_YIELD,
                reason="Model safety classifier blocked this action.",
                rule_id="model_blocked",
                requires_release_holds=True,
            )

        # 3. Hard OS security boundaries: Secure Desktop (UAC / Lock screen) & UIPI Elevation.
        if fg.on_secure_desktop:
            return PolicyDecision(
                verdict=PolicyVerdict.BLOCK_AND_YIELD,
                reason="Windows Secure Desktop / UAC is active; user must act manually.",
                rule_id="secure_desktop_boundary",
                requires_release_holds=True,
            )

        if fg.is_elevated:
            return PolicyDecision(
                verdict=PolicyVerdict.BLOCK_AND_YIELD,
                reason=(
                    f"Target window '{fg.process_name}' is elevated (UIPI blocks standard SendInput). "
                    "Yielding to user."
                ),
                rule_id="uipi_elevated_window",
                requires_release_holds=True,
            )

        # 4. Protected security / antivirus / password-manager processes: never automate silently.
        proc_lower = fg.process_name.lower()
        title_lower = fg.window_title.lower()
        for protected in self.config.protected_processes:
            p = protected.lower()
            if p in proc_lower or (len(p) >= 6 and p in title_lower):
                return PolicyDecision(
                    verdict=PolicyVerdict.BLOCK_AND_YIELD,
                    reason=(
                        f"Protected security/credential surface detected ({fg.process_name} / "
                        f"'{fg.window_title}'); yielding to user."
                    ),
                    rule_id="protected_app_boundary",
                    requires_release_holds=True,
                )

        # 4b. Safe app-launch allowlist gate (blocks arbitrary binaries/shells/admin tools).
        if action.kind == ActionKind.LAUNCH_APP:
            if not is_safe_launch_app(action.app_name):
                return PolicyDecision(
                    verdict=PolicyVerdict.BLOCK_AND_YIELD,
                    reason=(
                        f"App '{action.app_name}' is not in the sovereign safe-launch allowlist; "
                        "yielding to user."
                    ),
                    rule_id="unapproved_app_launch",
                    requires_release_holds=True,
                )

        # 5. Focus verification before typing or keystrokes.
        if (
            self.config.require_focus_verification_before_typing
            and action.kind in _TYPING_AND_KEY_ACTIONS
        ):
            if action.expected_process and action.expected_process.lower() != proc_lower:
                return PolicyDecision(
                    verdict=PolicyVerdict.REQUIRE_REOBSERVE,
                    reason=(
                        f"Foreground focus drifted: expected process '{action.expected_process}', "
                        f"actual '{fg.process_name}'."
                    ),
                    rule_id="focus_process_mismatch",
                    requires_release_holds=True,
                )
            if (
                action.expected_window_title_substr
                and action.expected_window_title_substr.lower() not in title_lower
            ):
                return PolicyDecision(
                    verdict=PolicyVerdict.REQUIRE_REOBSERVE,
                    reason=(
                        f"Foreground window title drifted: expected substring "
                        f"'{action.expected_window_title_substr}', actual '{fg.window_title}'."
                    ),
                    rule_id="focus_title_mismatch",
                    requires_release_holds=True,
                )

        # 6. Identify consequential / submit / destructive actions deterministically.
        consequential_reason = self._detect_consequential_reason(action, fg)
        has_embedded_newline = (
            action.kind == ActionKind.TYPE_TEXT
            and ("\n" in (action.text or "") or "\r" in (action.text or ""))
        )
        is_submit = bool(
            action.is_submit_like
            or action.press_enter
            or has_embedded_newline
            or (action.kind == ActionKind.KEY_PRESS and (action.key or "").lower() in ("enter", "return"))
            or (consequential_reason is not None)
        )

        # 7. Mandatory fresh screen observation before submitting/committing.
        if (
            is_submit
            and self.config.require_reobserve_before_submit
            and not reobserved_since_last_mutation
        ):
            return PolicyDecision(
                verdict=PolicyVerdict.REQUIRE_REOBSERVE,
                reason="Must capture and verify a fresh screenshot after typing before submitting.",
                rule_id="reobserve_before_submit",
            )

        # 8. Confirmation gate (model-flagged OR deterministic policy match).
        if (
            action.model_safety_decision == "require_confirmation"
            or consequential_reason is not None
        ) and not user_confirmed:
            reason = consequential_reason or "Model requested explicit user confirmation."
            return PolicyDecision(
                verdict=PolicyVerdict.REQUIRE_CONFIRMATION,
                reason=reason,
                rule_id="consequential_action_gate",
            )

        return PolicyDecision(
            verdict=PolicyVerdict.ALLOW,
            reason="Passed deterministic safety and focus checks.",
            rule_id="allowed",
        )

    def _detect_consequential_reason(
        self, action: DesktopAction, fg: ForegroundContext
    ) -> str | None:
        proc_lower = fg.process_name.lower()
        haystack = " ".join(
            [
                action.intent.lower(),
                (action.annotation_label or "").lower(),
                fg.focused_control_name.lower(),
            ]
        )

        # High-risk keyboard shortcuts.
        if action.kind == ActionKind.HOTKEY and action.keys:
            norm_keys = {k.strip().lower() for k in action.keys}
            if {"shift", "delete"}.issubset(norm_keys) or {"shift", "del"}.issubset(norm_keys):
                return "Permanent file delete shortcut (Shift+Delete) requires confirmation."
            if proc_lower == "explorer.exe" and (
                "delete" in norm_keys
                or "del" in norm_keys
                or {"ctrl", "d"}.issubset(norm_keys)
                or {"control", "d"}.issubset(norm_keys)
            ):
                return (
                    "File delete shortcut on Windows Explorer / Desktop ('explorer.exe') "
                    "requires explicit confirmation."
                )
            if {"win", "r"}.issubset(norm_keys) or {"lwin", "r"}.issubset(norm_keys):
                return "Run dialog shortcut (Win+R) requires confirmation."
            if {"ctrl", "enter"}.issubset(norm_keys) or {"control", "enter"}.issubset(norm_keys):
                if any(m in proc_lower for m in self.config.mail_and_chat_processes):
                    return (
                        f"Send shortcut (Ctrl+Enter) in messaging/mail app '{fg.process_name}' "
                        "requires confirmation."
                    )

        # Pressing Delete/Del on Windows Explorer / Desktop can delete selected files or icons.
        if action.kind in (ActionKind.KEY_PRESS, ActionKind.KEY_DOWN) and (
            action.key or ""
        ).strip().lower() in ("delete", "del"):
            if proc_lower == "explorer.exe":
                return (
                    "Delete key press on Windows Explorer / Desktop ('explorer.exe') "
                    "requires explicit confirmation."
                )

        # Pressing Enter directly in mail/chat or explicit submit intent.
        if action.is_submit_like:
            return f"Action marked as submit/commit ('{action.intent or action.kind.value}')."

        # Keyword scan on target control label & action intent.
        for kw in self.config.confirmation_label_keywords:
            if self._contains_whole_phrase(haystack, kw):
                return (
                    f"Consequential keyword '{kw}' matched target/intent "
                    f"(control='{fg.focused_control_name}', intent='{action.intent}')."
                )

        return None

    @staticmethod
    def _contains_whole_phrase(text: str, phrase: str) -> bool:
        import re

        pattern = r"(?<![a-z0-9])" + re.escape(phrase.lower()) + r"(?![a-z0-9])"
        return re.search(pattern, text) is not None
