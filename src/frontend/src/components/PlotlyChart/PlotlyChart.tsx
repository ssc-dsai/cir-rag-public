import { useEffect, useRef } from "react";
import Plotly from "plotly.js-basic-dist";

interface Props {
    spec: any;
    chartId: string;
}

export const PlotlyChart = ({ spec, chartId }: Props) => {
    const chartRef = useRef<HTMLDivElement>(null);

    useEffect(() => {
        if (chartRef.current && spec) {
            try {
                // Parse spec if it's a string
                const plotData = typeof spec === "string" ? JSON.parse(spec) : spec;

                // Extract data and layout from spec
                const data = plotData.data || [];
                const layout = plotData.layout || {};
                const config = plotData.config || { responsive: true, displayModeBar: true };

                // Ensure layout has some defaults
                const finalLayout = {
                    autosize: true,
                    margin: { t: 40, r: 120, b: 40, l: 60 },
                    ...layout
                };

                // Render the plot
                Plotly.newPlot(chartRef.current, data, finalLayout, config);
            } catch (error) {
                console.error("Error rendering Plotly chart:", error);
                if (chartRef.current) {
                    const errorDiv = document.createElement("div");
                    errorDiv.style.cssText = "color: red; padding: 10px;";
                    errorDiv.textContent = `Error rendering chart: ${error}`;
                    chartRef.current.replaceChildren(errorDiv);
                }
            }
        }

        // Cleanup on unmount
        return () => {
            if (chartRef.current) {
                Plotly.purge(chartRef.current);
            }
        };
    }, [spec]);

    return (
        <div
            ref={chartRef}
            id={chartId}
            style={{
                width: "100%",
                minHeight: "400px",
                marginTop: "10px",
                marginBottom: "10px"
            }}
        />
    );
};
