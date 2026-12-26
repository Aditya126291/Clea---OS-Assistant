import {
  useCallback,
  useEffect,
  useRef,
  useState,
  type FocusEvent as ReactFocusEvent,
  type PointerEvent as ReactPointerEvent,
} from "react";
import { useCleaStore } from "@/protocol/store";
import type { CallState, VoiceState } from "@/protocol/types";

export type CommanderVoiceMode = "ptt" | "always_on";

export type VoiceDisplayState =
  "Ready" | "Listening" | "Thinking" | "Speaking" | "Connecting" | "Error";

type PttSource = "pointer" | "keyboard";

function isEditableElement(node: EventTarget | null): boolean {
  if (!node || typeof node !== "object") return false;
  const el = node as Partial<HTMLElement>;
  const tag = typeof el.tagName === "string" ? el.tagName.toUpperCase() : "";
  if (tag === "INPUT" || tag === "TEXTAREA" || tag === "SELECT") {
    return true;
  }
  if (el.isContentEditable) {
    return true;
  }
  if (typeof el.getAttribute === "function") {
    const ce = el.getAttribute("contenteditable");
    if (ce === "" || ce === "true") return true;
    if (el.getAttribute("role") === "textbox") return true;
  }
  if (typeof el.closest === "function") {
    if (el.closest('[contenteditable="true"], [contenteditable=""], [role="textbox"]')) {
      return true;
    }
  }
  return false;
}

function isVoiceLive(voiceState: VoiceState, callState: CallState): boolean {
  return (
    callState === "active" ||
    callState === "connecting" ||
    voiceState === "listening" ||
    voiceState === "thinking" ||
    voiceState === "speaking" ||
    voiceState === "reconnecting"
  );
}

export function deriveVoiceDisplayState(
  voiceState: VoiceState,
  callState: CallState,
  isHoldingPtt: boolean,
): VoiceDisplayState {
  if (voiceState === "error") return "Error";
  if (voiceState === "listening") return "Listening";
  if (voiceState === "thinking") return "Thinking";
  if (voiceState === "speaking") return "Speaking";
  if (voiceState === "reconnecting" || callState === "connecting") return "Connecting";
  if (callState === "active") return "Listening";
  if (isHoldingPtt) return "Connecting";
  return "Ready";
}

export interface UsePushToTalkResult {
  mode: CommanderVoiceMode;
  setMode: (nextMode: CommanderVoiceMode) => void;
  toggleAlwaysOn: () => void;
  toggleAlwaysOnCall: () => void;
  isHoldingPtt: boolean;
  isVoiceActive: boolean;
  displayState: VoiceDisplayState;
  voiceState: VoiceState;
  callState: CallState;
  voiceError: string | null;
  pttButtonHandlers: {
    onPointerDown: (e: ReactPointerEvent<HTMLButtonElement>) => void;
    onPointerUp: (e: ReactPointerEvent<HTMLButtonElement>) => void;
    onPointerCancel: (e: ReactPointerEvent<HTMLButtonElement>) => void;
    onBlur: (e: ReactFocusEvent<HTMLButtonElement>) => void;
  };
}

export function usePushToTalk(): UsePushToTalkResult {
  const voiceState = useCleaStore((s) => s.voiceState);
  const callState = useCleaStore((s) => s.callState);
  const voiceError = useCleaStore((s) => s.voiceError);
  const startVoiceCall = useCleaStore((s) => s.startVoiceCall);
  const endVoiceCall = useCleaStore((s) => s.endVoiceCall);

  const [mode, setModeState] = useState<CommanderVoiceMode>("ptt");
  const [isHoldingPtt, setIsHoldingPtt] = useState(false);

  const liveVoice = isVoiceLive(voiceState, callState);

  const [alwaysOnState, setAlwaysOnState] = useState<{
    active: boolean;
    prevLiveVoice: boolean;
    prevVoiceState: VoiceState;
  }>({
    active: false,
    prevLiveVoice: liveVoice,
    prevVoiceState: voiceState,
  });

  if (alwaysOnState.prevLiveVoice !== liveVoice || alwaysOnState.prevVoiceState !== voiceState) {
    const remoteEnded = alwaysOnState.prevLiveVoice && !liveVoice;
    const failedToStart = !liveVoice && voiceState === "error";
    const nextActive =
      mode === "always_on"
        ? liveVoice
          ? true
          : remoteEnded || failedToStart
            ? false
            : alwaysOnState.active
        : false;
    setAlwaysOnState({
      active: nextActive,
      prevLiveVoice: liveVoice,
      prevVoiceState: voiceState,
    });
  }

  const modeRef = useRef<CommanderVoiceMode>(mode);
  const pttSourceRef = useRef<PttSource | null>(null);
  const callRequestedRef = useRef(false);
  const liveVoiceRef = useRef(liveVoice);
  const prevLiveVoiceRef = useRef(liveVoice);
  const startRef = useRef(startVoiceCall);
  const endRef = useRef(endVoiceCall);

  useEffect(() => {
    modeRef.current = mode;
  }, [mode]);

  useEffect(() => {
    const wasLive = prevLiveVoiceRef.current;
    prevLiveVoiceRef.current = liveVoice;
    liveVoiceRef.current = liveVoice;

    if (liveVoice) {
      callRequestedRef.current = true;
    } else if (pttSourceRef.current === null && modeRef.current === "ptt") {
      callRequestedRef.current = false;
    } else if (modeRef.current === "always_on" && (wasLive || voiceState === "error")) {
      callRequestedRef.current = false;
    }
  }, [liveVoice, voiceState]);

  useEffect(() => {
    startRef.current = startVoiceCall;
    endRef.current = endVoiceCall;
  }, [startVoiceCall, endVoiceCall]);

  const startCallOnce = useCallback(() => {
    if (callRequestedRef.current || liveVoiceRef.current) return;
    callRequestedRef.current = true;
    void Promise.resolve(startRef.current()).finally(() => {
      const current = useCleaStore.getState();
      if (!isVoiceLive(current.voiceState, current.callState) && current.voiceState === "error") {
        callRequestedRef.current = false;
        setAlwaysOnState((prev) => (prev.active ? { ...prev, active: false } : prev));
      }
    });
  }, []);

  const stopCallOnce = useCallback(() => {
    if (!callRequestedRef.current && !liveVoiceRef.current) return;
    callRequestedRef.current = false;
    void endRef.current();
  }, []);

  const beginPtt = useCallback(
    (source: PttSource) => {
      if (modeRef.current !== "ptt") return;
      if (pttSourceRef.current !== null) return;
      pttSourceRef.current = source;
      setIsHoldingPtt(true);
      startCallOnce();
    },
    [startCallOnce],
  );

  const endPtt = useCallback(
    (source?: PttSource) => {
      if (pttSourceRef.current === null) return;
      if (source && pttSourceRef.current !== source) return;
      pttSourceRef.current = null;
      setIsHoldingPtt(false);
      stopCallOnce();
    },
    [stopCallOnce],
  );

  const setMode = useCallback(
    (nextMode: CommanderVoiceMode) => {
      if (nextMode === modeRef.current) return;
      modeRef.current = nextMode;
      setModeState(nextMode);

      if (nextMode === "always_on") {
        pttSourceRef.current = null;
        setIsHoldingPtt(false);
        setAlwaysOnState((prev) => ({ ...prev, active: true }));
        startCallOnce();
      } else {
        pttSourceRef.current = null;
        setIsHoldingPtt(false);
        setAlwaysOnState((prev) => ({ ...prev, active: false }));
        stopCallOnce();
      }
    },
    [startCallOnce, stopCallOnce],
  );

  const toggleAlwaysOn = useCallback(() => {
    setMode(modeRef.current === "always_on" ? "ptt" : "always_on");
  }, [setMode]);

  const toggleAlwaysOnCall = useCallback(() => {
    if (modeRef.current !== "always_on") {
      setMode("always_on");
      return;
    }
    if (callRequestedRef.current || liveVoiceRef.current) {
      setAlwaysOnState((prev) => ({ ...prev, active: false }));
      stopCallOnce();
    } else {
      setAlwaysOnState((prev) => ({ ...prev, active: true }));
      startCallOnce();
    }
  }, [setMode, startCallOnce, stopCallOnce]);

  useEffect(() => {
    const handleKeyDown = (e: KeyboardEvent) => {
      if (modeRef.current !== "ptt") return;
      if (e.repeat) return;
      if (!e.altKey || e.ctrlKey || e.metaKey) return;
      if (e.code !== "Space" && e.key !== " ") return;
      if (isEditableElement(e.target) || isEditableElement(document.activeElement)) {
        return;
      }
      e.preventDefault();
      beginPtt("keyboard");
    };

    const handleKeyUp = (e: KeyboardEvent) => {
      if (pttSourceRef.current !== "keyboard") return;
      if (e.code === "Space" || e.key === " " || e.key === "Alt") {
        endPtt("keyboard");
      }
    };

    const handleWindowPointerEnd = () => {
      if (pttSourceRef.current === "pointer") {
        endPtt("pointer");
      }
    };

    const handleWindowBlur = () => {
      if (pttSourceRef.current !== null) {
        endPtt();
      }
    };

    window.addEventListener("keydown", handleKeyDown);
    window.addEventListener("keyup", handleKeyUp);
    window.addEventListener("pointerup", handleWindowPointerEnd);
    window.addEventListener("pointercancel", handleWindowPointerEnd);
    window.addEventListener("blur", handleWindowBlur);

    return () => {
      window.removeEventListener("keydown", handleKeyDown);
      window.removeEventListener("keyup", handleKeyUp);
      window.removeEventListener("pointerup", handleWindowPointerEnd);
      window.removeEventListener("pointercancel", handleWindowPointerEnd);
      window.removeEventListener("blur", handleWindowBlur);

      // End any active Push-to-Talk hold on unmount so the mic is never left latched open.
      if (pttSourceRef.current !== null) {
        pttSourceRef.current = null;
        if (callRequestedRef.current || liveVoiceRef.current) {
          callRequestedRef.current = false;
          void endRef.current();
        }
      }
    };
  }, [beginPtt, endPtt]);

  const onPointerDown = useCallback(
    (e: ReactPointerEvent<HTMLButtonElement>) => {
      if (e.button > 0) return;
      beginPtt("pointer");
    },
    [beginPtt],
  );

  const onPointerUp = useCallback(
    (_e: ReactPointerEvent<HTMLButtonElement>) => {
      endPtt("pointer");
    },
    [endPtt],
  );

  const onPointerCancel = useCallback(
    (_e: ReactPointerEvent<HTMLButtonElement>) => {
      endPtt("pointer");
    },
    [endPtt],
  );

  const onBlur = useCallback(
    (_e: ReactFocusEvent<HTMLButtonElement>) => {
      if (pttSourceRef.current === "pointer") {
        endPtt("pointer");
      }
    },
    [endPtt],
  );

  const displayState = deriveVoiceDisplayState(voiceState, callState, isHoldingPtt);
  const isVoiceActive = liveVoice || isHoldingPtt || (mode === "always_on" && alwaysOnState.active);

  return {
    mode,
    setMode,
    toggleAlwaysOn,
    toggleAlwaysOnCall,
    isHoldingPtt,
    isVoiceActive,
    displayState,
    voiceState,
    callState,
    voiceError,
    pttButtonHandlers: {
      onPointerDown,
      onPointerUp,
      onPointerCancel,
      onBlur,
    },
  };
}
