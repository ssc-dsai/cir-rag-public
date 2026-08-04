import { useMemo } from "react";
import { Stack } from "@fluentui/react";
import { marked } from "marked";
import DOMPurify from "dompurify";
import { Light as SyntaxHighlighter } from "react-syntax-highlighter";
import json from "react-syntax-highlighter/dist/esm/languages/hljs/json";
import sql from "react-syntax-highlighter/dist/esm/languages/hljs/sql";
import { a11yLight } from "react-syntax-highlighter/dist/esm/styles/hljs";

import styles from "./AnalysisPanel.module.css";

import { Thoughts } from "../../api";

SyntaxHighlighter.registerLanguage("json", json);
SyntaxHighlighter.registerLanguage("sql", sql);

interface Props {
    thoughts: Thoughts[];
}

/**
 * Extract fenced code blocks from markdown text and return an array of
 * segments that alternate between prose (markdown) and code blocks.
 * Each segment is either { type: "md", text } or { type: "code", lang, text }.
 */
type Segment = { type: "md"; text: string } | { type: "code"; lang: string; text: string };

function splitCodeBlocks(raw: string): Segment[] {
    const segments: Segment[] = [];
    const codeBlockRe = /```(\w*)\n([\s\S]*?)```/g;
    let lastIndex = 0;
    let match: RegExpExecArray | null;

    while ((match = codeBlockRe.exec(raw)) !== null) {
        // Text before this code block
        if (match.index > lastIndex) {
            segments.push({ type: "md", text: raw.slice(lastIndex, match.index) });
        }
        segments.push({ type: "code", lang: match[1] || "sql", text: match[2].trimEnd() });
        lastIndex = match.index + match[0].length;
    }

    // Remaining text after last code block
    if (lastIndex < raw.length) {
        segments.push({ type: "md", text: raw.slice(lastIndex) });
    }

    return segments;
}

/** Render a markdown string as sanitised HTML. */
function renderMarkdown(text: string): string {
    return DOMPurify.sanitize(marked.parse(text, { async: false }) as string);
}

/** Render a string description with markdown + syntax-highlighted code blocks. */
const ThoughtDescription = ({ text }: { text: string }) => {
    const segments = useMemo(() => splitCodeBlocks(text), [text]);

    return (
        <div className={styles.tDescription}>
            {segments.map((seg, i) =>
                seg.type === "code" ? (
                    <SyntaxHighlighter
                        key={i}
                        language={seg.lang === "sql" ? "sql" : "json"}
                        wrapLongLines
                        className={styles.tCodeBlock}
                        style={a11yLight}
                    >
                        {seg.text}
                    </SyntaxHighlighter>
                ) : (
                    <div key={i} className={styles.tMarkdown} dangerouslySetInnerHTML={{ __html: renderMarkdown(seg.text) }} />
                )
            )}
        </div>
    );
};

export const ThoughtProcess = ({ thoughts }: Props) => {
    return (
        <ul className={styles.tList}>
            {thoughts.map((t, ind) => {
                return (
                    <li className={styles.tListItem} key={ind}>
                        <div className={styles.tStep}>{t.title}</div>
                        <Stack horizontal tokens={{ childrenGap: 5 }}>
                            {t.props &&
                                (Object.keys(t.props) || []).map((k: any) => (
                                    <span className={styles.tProp} key={k}>
                                        {k}: {JSON.stringify(t.props?.[k])}
                                    </span>
                                ))}
                        </Stack>
                        {Array.isArray(t.description) ? (
                            <SyntaxHighlighter language="json" wrapLongLines className={styles.tCodeBlock} style={a11yLight}>
                                {JSON.stringify(t.description, null, 2)}
                            </SyntaxHighlighter>
                        ) : typeof t.description === "string" ? (
                            <ThoughtDescription text={t.description} />
                        ) : (
                            <div>{t.description}</div>
                        )}
                    </li>
                );
            })}
        </ul>
    );
};
