import EChartBox, { type ChartOption } from "./EChartBox";
import { decimal } from "../utils/format";

export default function CorrelationHeatmap({label, data, className}: {
  label: string;
  data: {names: string[]; matrix: (number | null)[][]};
  className?: string;
}) {
  const items = data.matrix.flatMap((row, a) => row.flatMap((r, b) => r == null ? [] : [[b, a, r]]));
  const option: ChartOption = {animation: false,
    tooltip: {position: "top", renderMode: "richText", formatter: (event) => {
      const value = !Array.isArray(event) ? event.value : null;
      if (!Array.isArray(value)) return "";
      return `${data.names[Number(value[0])]} × ${data.names[Number(value[1])]}\nr = ${decimal(Number(value[2]),3)}`;
    }},
    grid: {left: 74, top: 10, right: 15, bottom: 72},
    xAxis: {type: "category", data: data.names, axisLabel: {rotate: 55, color: "#a7b7c5", hideOverlap: true}},
    yAxis: {type: "category", data: data.names, axisLabel: {color: "#a7b7c5", hideOverlap: true}},
    visualMap: {min: -1, max: 1, orient: "horizontal", bottom: 0, left: "center",
      textStyle: {color: "#a7b7c5"}, inRange: {color: ["#4086cd", "#202d40", "#ee746f"]}},
    series: [{type: "heatmap", data: items, emphasis: {itemStyle: {borderColor: "#f4eadb", borderWidth: 1}}}],
  };
  return <EChartBox label={label} option={option} className={className} />;
}
