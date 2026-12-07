import { useEffect, useRef, useState } from "react";
import { Icon } from "./Icon";

interface Props {
  onSend: (text: string) => void;
  onStop: () => void;
  pending: boolean;
  autoFocusKey: string;
}

export function Composer({ onSend, onStop, pending, autoFocusKey }: Props) {
  const [text, setText] = useState("");
  const ref = useRef<HTMLTextAreaElement>(null);

  useEffect(() => ref.current?.focus(), [autoFocusKey]);
  useEffect(() => {
    const el = ref.current;
    if (!el) return;
    el.style.height = "auto";
    el.style.height = Math.min(el.scrollHeight, 200) + "px";
  }, [text]);

  const submit = () => {
    const q = text.trim();
    if (q.length < 2 || pending) return;
    onSend(q);
    setText("");
  };

  return (
    <form className="composer" onSubmit={(e) => { e.preventDefault(); submit(); }}>
      <textarea
        ref={ref}
        value={text}
        rows={1}
        maxLength={2000}
        placeholder="Ask about patients, visits, medicines…"
        aria-label="Your question"
        onChange={(e) => setText(e.target.value)}
        onKeyDown={(e) => {
          if (e.key === "Enter" && !e.shiftKey && !e.nativeEvent.isComposing) {
            e.preventDefault();
            submit();
          }
        }}
      />
      {pending ? (
        <button type="button" className="btn btn-icon" onClick={onStop} aria-label="Stop waiting">
          <Icon name="stop" size={16} />
        </button>
      ) : (
        <button type="submit" className="btn btn-icon btn-primary" disabled={text.trim().length < 2} aria-label="Send">
          <Icon name="send" size={16} />
        </button>
      )}
    </form>
  );
}
