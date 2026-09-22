/**
 * CodeMirror editor for Python strategy source. Same theme as the
 * playground JSON editor so the wizard and detail page match the rest
 * of the app. Language mode is omitted so we don't pull an extra package;
 * the editor still has line numbers, matching brackets, and indent.
 */
import { useMemo } from "react";
import CodeMirror from "@uiw/react-codemirror";
import { EditorView } from "@codemirror/view";
import type { Extension } from "@codemirror/state";

import { useTheme } from "@/contexts/ThemeContext";
import { useTradingMode } from "@/contexts/TradingModeContext";

interface PythonEditorProps {
  value: string;
  onChange?: (value: string) => void;
  readOnly?: boolean;
  className?: string;
}

const createBaseTheme = (isDark: boolean): Extension => {
  const borderColor = isDark ? "rgba(255, 255, 255, 0.1)" : "rgba(0, 0, 0, 0.1)";
  const gutterBg = isDark ? "rgba(255, 255, 255, 0.025)" : "rgba(0, 0, 0, 0.02)";

  return EditorView.theme({
    "&": {
      fontSize: "13px",
      fontFamily:
        'ui-monospace, SFMono-Regular, "SF Mono", Menlo, Consolas, monospace',
      height: "100%",
      backgroundColor: "transparent",
    },
    "&.cm-editor": { height: "100%", backgroundColor: "transparent" },
    ".cm-scroller": { overflow: "auto", height: "100%", backgroundColor: "transparent" },
    ".cm-content": { padding: "12px 0", lineHeight: "20px", backgroundColor: "transparent" },
    ".cm-line": { padding: "0 12px" },
    ".cm-gutters": {
      backgroundColor: gutterBg,
      borderRight: `1px solid ${borderColor}`,
      paddingRight: "4px",
    },
    ".cm-gutter": { minWidth: "40px" },
    ".cm-gutterElement": { padding: "0 8px 0 12px", lineHeight: "20px" },
    "&.cm-focused": { outline: "none" },
  });
};

export function PythonEditor({
  value,
  onChange,
  readOnly = false,
  className = "",
}: PythonEditorProps) {
  const { theme } = useTheme();
  const { isSandbox } = useTradingMode();
  const isDark = theme === "dark" || isSandbox;

  const extensions = useMemo(() => [createBaseTheme(isDark)], [isDark]);

  return (
    <div className={`h-full w-full overflow-hidden rounded-md border border-input ${className}`}>
      <CodeMirror
        value={value}
        onChange={onChange}
        extensions={extensions}
        readOnly={readOnly}
        height="100%"
        theme={isDark ? "dark" : "light"}
        basicSetup={{
          lineNumbers: true,
          highlightActiveLineGutter: true,
          highlightActiveLine: true,
          foldGutter: true,
          indentOnInput: true,
          bracketMatching: true,
          closeBrackets: true,
          autocompletion: false,
          tabSize: 4,
        }}
      />
    </div>
  );
}
