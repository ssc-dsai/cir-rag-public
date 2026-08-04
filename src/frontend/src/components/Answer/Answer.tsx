import { useMemo, useEffect, useRef } from "react";
import { Stack, IconButton } from "@fluentui/react";
import DOMPurify from "dompurify";
import Plotly from "plotly.js-basic-dist";

import styles from "./Answer.module.css";

import { RAGChatCompletion } from "../../api/models";
import { parseAnswerToHtml } from "./AnswerParser";
import { AnswerIcon } from "./AnswerIcon";

interface Props {
    answer: RAGChatCompletion;
    isSelected?: boolean;
    isStreaming: boolean;
    onThoughtProcessClicked: () => void;
    onFollowupQuestionClicked?: (question: string) => void;
    showFollowupQuestions?: boolean;
}

export const Answer = ({
    answer,
    isSelected,
    isStreaming,
    onThoughtProcessClicked,
    onFollowupQuestionClicked,
    showFollowupQuestions
}: Props) => {
    const answerTextRef = useRef<HTMLDivElement>(null);
    const followupQuestions = answer.context.followup_questions;
    const messageContent = answer.message.content;
    const parsedAnswer = useMemo(() => parseAnswerToHtml(messageContent, isStreaming), [messageContent, isStreaming]);

    const sanitizedAnswerHtml = DOMPurify.sanitize(parsedAnswer.answerHtml);

    // Render Plotly charts after HTML is rendered
    useEffect(() => {
        if (answerTextRef.current && parsedAnswer.plotlySpecs.length > 0) {
            const placeholders = answerTextRef.current.querySelectorAll(".plotly-chart-placeholder");
            placeholders.forEach((placeholder, index) => {
                const chartId = placeholder.getAttribute("data-chart-id");
                if (chartId !== null) {
                    const chartIndex = parseInt(chartId, 10);
                    const spec = parsedAnswer.plotlySpecs[chartIndex];

                    if (spec && placeholder instanceof HTMLElement) {
                        try {
                            const data = spec.data || [];
                            const layout = spec.layout || {};
                            const config = spec.config || { responsive: true, displayModeBar: true };

                            const finalLayout = {
                                autosize: true,
                                margin: { t: 50, r: 30, b: 50, l: 70 },
                                ...layout
                            };

                            const finalConfig = {
                                ...config,
                                responsive: true,
                                displayModeBar: true
                            };

                            Plotly.newPlot(placeholder, data, finalLayout, finalConfig);
                        } catch (error) {
                            console.error("Error rendering Plotly chart:", error);
                            const errorDiv = document.createElement("div");
                            errorDiv.style.cssText = "color: red; padding: 10px;";
                            errorDiv.textContent = `Error rendering chart: ${error}`;
                            placeholder.replaceChildren(errorDiv);
                        }
                    }
                }
            });
        }

        // Cleanup on unmount
        return () => {
            if (answerTextRef.current) {
                const placeholders = answerTextRef.current.querySelectorAll(".plotly-chart-placeholder");
                placeholders.forEach(placeholder => {
                    if (placeholder instanceof HTMLElement) {
                        Plotly.purge(placeholder);
                    }
                });
            }
        };
    }, [parsedAnswer]);

    return (
        <Stack className={`${styles.answerContainer} ${isSelected && styles.selected}`} verticalAlign="space-between">
            <Stack.Item>
                <Stack horizontal horizontalAlign="space-between">
                    <AnswerIcon />
                    <div>
                        <IconButton
                            style={{ color: "black" }}
                            iconProps={{ iconName: "Lightbulb" }}
                            title="Show thought process"
                            ariaLabel="Show thought process"
                            onClick={() => onThoughtProcessClicked()}
                            disabled={!answer.context.thoughts?.length}
                        />
                    </div>
                </Stack>
            </Stack.Item>

            <Stack.Item grow>
                <div ref={answerTextRef} className={styles.answerText} dangerouslySetInnerHTML={{ __html: sanitizedAnswerHtml }}></div>
            </Stack.Item>

            {!!followupQuestions?.length && showFollowupQuestions && onFollowupQuestionClicked && (
                <Stack.Item>
                    <Stack horizontal wrap tokens={{ childrenGap: 6 }}>
                        <span className={styles.followupQuestionLearnMore}>Follow-up questions:</span>
                        {followupQuestions.map((x, i) => {
                            return (
                                <a key={i} className={styles.followupQuestion} title={x} onClick={() => onFollowupQuestionClicked(x)}>
                                    {`${x}`}
                                </a>
                            );
                        })}
                    </Stack>
                </Stack.Item>
            )}
        </Stack>
    );
};
