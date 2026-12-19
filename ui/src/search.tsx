// The search field. Plain words search text; NotesCTL's query syntax (tag:,
// folder:, has:, created:, AND/OR/NOT) is colored in place as you type, with
// completions from your own tags and folders.
import { forwardRef, useImperativeHandle, useMemo, useRef, useState } from "react";
import { Bookmark, Search, X } from "lucide-react";
import { suggest, tokenize, type Suggestion, type Vocabulary } from "./query";

export type SearchHandle = { focus(): void };

type Props = {
  value: string;
  vocabulary: Vocabulary;
  placeholder: string;
  canSave: boolean;
  onChange(value: string): void;
  onSubmit(value: string): void;
  onSave(): void;
  onClear(): void;
};

export const SearchField = forwardRef<SearchHandle, Props>(function SearchField({ value, vocabulary, placeholder, canSave, onChange, onSubmit, onSave, onClear }, ref) {
  const input = useRef<HTMLInputElement>(null);
  const mirror = useRef<HTMLDivElement>(null);
  const [caret, setCaret] = useState(0);
  const [focused, setFocused] = useState(false);
  const [active, setActive] = useState(0);
  const [dismissed, setDismissed] = useState(false);
  useImperativeHandle(ref, () => ({ focus: () => input.current?.focus() }));

  const tokens = useMemo(() => tokenize(value), [value]);
  const completion = useMemo(() => suggest(value, caret, vocabulary), [value, caret, vocabulary]);
  const open = focused && !dismissed && completion.items.length > 0;

  const accept = (item: Suggestion) => {
    const next = value.slice(0, completion.from) + item.insert + value.slice(completion.to);
    const position = completion.from + item.insert.length;
    onChange(next);
    setActive(0);
    requestAnimationFrame(() => {
      input.current?.setSelectionRange(position, position);
      setCaret(position);
    });
  };

  const sync = () => {
    setCaret(input.current?.selectionStart ?? value.length);
    if (mirror.current && input.current) mirror.current.scrollLeft = input.current.scrollLeft;
  };

  return (
    <div className={`search ${focused ? "focused" : ""}`}>
      <Search size={14} className="search-icon" />
      <div className="search-box">
        <div className="search-mirror" ref={mirror} aria-hidden>
          {tokens.map((token, index) => (
            <span key={index} className={`tk tk-${token.kind}`}>
              {token.text}
            </span>
          ))}
        </div>
        <input
          ref={input}
          value={value}
          placeholder={placeholder}
          spellCheck={false}
          autoComplete="off"
          aria-label="Search notes"
          onChange={(event) => {
            onChange(event.target.value);
            setActive(0);
            setDismissed(false);
            setCaret(event.target.selectionStart ?? event.target.value.length);
          }}
          onSelect={sync}
          onScroll={sync}
          onKeyUp={sync}
          onFocus={() => setFocused(true)}
          onBlur={() => setTimeout(() => setFocused(false), 120)}
          onKeyDown={(event) => {
            if (open && (event.key === "ArrowDown" || event.key === "ArrowUp")) {
              event.preventDefault();
              setActive((index) => (index + (event.key === "ArrowDown" ? 1 : -1) + completion.items.length) % completion.items.length);
            } else if (open && event.key === "Tab") {
              event.preventDefault();
              accept(completion.items[active]);
            } else if (event.key === "Enter") {
              event.preventDefault();
              if (open && completion.items[active] && !value.slice(completion.from, completion.to).includes(":")) accept(completion.items[active]);
              else {
                setDismissed(true);
                onSubmit(value);
              }
            } else if (event.key === "Escape") {
              event.stopPropagation();
              if (open) setDismissed(true);
              else {
                onClear();
                input.current?.blur();
              }
            }
          }}
        />
      </div>
      {value && canSave && (
        <button className="icon-button small" title="Save this search" onMouseDown={(event) => event.preventDefault()} onClick={onSave}>
          <Bookmark size={13} />
        </button>
      )}
      {value && (
        <button className="icon-button small" title="Clear search" onMouseDown={(event) => event.preventDefault()} onClick={onClear}>
          <X size={13} />
        </button>
      )}
      {open && (
        <ul className="suggestions" role="listbox">
          {completion.items.map((item, index) => (
            <li
              key={item.label + index}
              role="option"
              aria-selected={index === active}
              className={`suggestion ${index === active ? "active" : ""}`}
              onMouseDown={(event) => {
                event.preventDefault();
                accept(item);
              }}
              onMouseEnter={() => setActive(index)}
            >
              <span className={`tk tk-${item.kind}`}>{item.label}</span>
              {item.detail && <span className="suggestion-detail">{item.detail}</span>}
            </li>
          ))}
          <li className="suggestion-hint">Tab to complete, Return to search</li>
        </ul>
      )}
    </div>
  );
});
