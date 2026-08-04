import { marked } from "marked";

type HtmlParsedAnswer = {
    answerHtml: string;
    plotlySpecs: any[];
};

// Configure marked options for better rendering
marked.setOptions({
    breaks: false,  // Don't convert single \n to <br> (reduces whitespace)
    gfm: true,      // GitHub Flavored Markdown
});

export function parseAnswerToHtml(answer: string, isStreaming: boolean): HtmlParsedAnswer {
    const plotlySpecs: any[] = [];

    // trim any whitespace from the end of the answer after removing follow-up questions
    let parsedAnswer = answer.trim();

    // Extract Plotly code blocks before markdown parsing
    const plotlyRegex = /```plotly\s*\n([\s\S]*?)\n```/g;
    let plotlyMatch;
    let plotlyCounter = 0;

    while ((plotlyMatch = plotlyRegex.exec(parsedAnswer)) !== null) {
        try {
            const plotlyJson = JSON.parse(plotlyMatch[1]);
            plotlySpecs.push(plotlyJson);

            // Replace the plotly block with a placeholder
            const placeholder = `<div class="plotly-chart-placeholder" data-chart-id="${plotlyCounter}"></div>`;
            parsedAnswer = parsedAnswer.replace(plotlyMatch[0], placeholder);
            plotlyCounter++;
        } catch (e) {
            console.error("Error parsing Plotly JSON:", e);
            // Leave the code block as-is if parsing fails
        }
    }

    // Reset regex lastIndex after use
    plotlyRegex.lastIndex = 0;

    // Parse markdown
    const htmlContent = marked.parse(parsedAnswer, { async: false }) as string;

    return {
        answerHtml: htmlContent,
        plotlySpecs
    };
}
