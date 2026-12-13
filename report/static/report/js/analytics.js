const chart = document.querySelector("[data-report-chart]");
const colors = ["#7367f0", "#19857e", "#dc8259", "#527cc0", "#955d91", "#677985", "#977729", "#bd5467"];

function node(tag, className, text) {
    const element = document.createElement(tag);
    if (className) element.className = className;
    if (text !== undefined) element.textContent = text;
    return element;
}

function svgNode(tag, attrs) {
    const element = document.createElementNS("http://www.w3.org/2000/svg", tag);
    for (const [key, value] of Object.entries(attrs)) element.setAttribute(key, value);
    return element;
}

function donut(body, points, format) {
    const total = points.reduce((sum, [, value]) => sum + value, 0);
    if (total <= 0) return false;
    const layout = node("div", "report-chart-donut-layout");
    const ring = node("div", "report-chart-donut");
    ring.setAttribute("aria-hidden", "true");
    const legend = node("ul", "report-chart-legend");
    let position = 0;
    const slices = points.filter(([, value]) => value > 0).map(([label, value], index) => {
        const color = colors[index % colors.length];
        const start = position;
        position += value / total * 100;
        const item = node("li");
        const swatch = node("span");
        swatch.style.backgroundColor = color;
        item.append(swatch, document.createTextNode(`${label} · ${format(value)} (${(position - start).toFixed(2)}%)`));
        legend.append(item);
        return `${color} ${start}% ${position}%`;
    });
    ring.style.backgroundImage = `conic-gradient(${slices.join(",")})`;
    layout.append(ring, legend);
    body.append(layout);
    return true;
}

function rankedBars(body, points, format) {
    const minimum = Math.min(0, ...points.map(([, value]) => value));
    const maximum = Math.max(0, ...points.map(([, value]) => value));
    const range = maximum - minimum || 1;
    const baseline = -minimum / range * 100;
    const list = node("ol", "report-chart-bars");
    for (const [label, value] of points) {
        const row = node("li", "report-chart-bar-row");
        const track = node("div", "report-chart-bar-track");
        track.setAttribute("aria-hidden", "true");
        const bar = node("span", value < 0 ? "report-chart-bar is-negative" : "report-chart-bar");
        const width = Math.abs(value) / range * 100;
        bar.style.width = `${width}%`;
        bar.style.left = `${value < 0 ? baseline - width : baseline}%`;
        track.append(bar);
        row.append(node("span", "report-chart-bar-label", label), track, node("span", "", format(value)));
        list.append(row);
    }
    body.append(list);
}

function timeline(body, points, format, columns) {
    const left = 64;
    const width = 720;
    const height = 175;
    const maximum = Math.max(0, ...points.map(([, value]) => value)) || 1;
    const gap = width / points.length;
    const svg = svgNode("svg", {
        viewBox: "0 0 800 196",
        class: "report-chart-line",
        role: "img",
        "aria-labelledby": "report-chart-title",
    });
    for (let step = 0; step <= 4; step++) {
        const y = 10 + step * height / 4;
        const label = svgNode("text", {x: left - 5, y: y + 4, "text-anchor": "end", fill: "currentColor", "font-size": "11"});
        label.textContent = format(maximum * (1 - step / 4), false);
        svg.append(svgNode("line", {x1: left, x2: left + width, y1: y, y2: y, class: "report-chart-grid"}), label);
    }
    const coordinates = points.map(([, value], index) => [
        left + (columns ? (index + 0.5) * gap : points.length === 1 ? width / 2 : index * width / (points.length - 1)),
        10 + height * (1 - value / maximum),
    ]);
    if (columns) {
        for (const [index, [x, y]] of coordinates.entries()) {
            const bar = svgNode("rect", {x: x - gap * 0.35, y, width: gap * 0.7, height: 10 + height - y, fill: "var(--erp-primary)"});
            const tooltip = svgNode("title", {});
            tooltip.textContent = `${points[index][0]} · ${format(points[index][1])}`;
            bar.append(tooltip);
            svg.append(bar);
        }
    } else {
        svg.append(svgNode("polyline", {points: coordinates.map(point => point.join(",")).join(" "), class: "report-chart-series"}));
        if (points.length <= 32) {
            for (const [index, [x, y]] of coordinates.entries()) {
                const dot = svgNode("circle", {cx: x, cy: y, r: 3, fill: "var(--erp-primary)"});
                const tooltip = svgNode("title", {});
                tooltip.textContent = `${points[index][0]} · ${format(points[index][1])}`;
                dot.append(tooltip);
                svg.append(dot);
            }
        }
    }
    const labels = node("div", "report-chart-labels");
    const count = Math.min(points.length, 4);
    for (let index = 0; index < count; index++) {
        const bucket = count === 1 ? 0 : Math.round(index * (points.length - 1) / (count - 1));
        labels.append(node("span", "", points[bucket][0]));
    }
    body.append(svg, labels);
}

if (chart) {
    const body = chart.querySelector("[data-chart-body]");
    const points = JSON.parse(document.getElementById("report-chart-data").textContent)
        .map(([label, value]) => [label, Number(value)])
        .filter(([, value]) => Number.isFinite(value));
    const numbers = new Intl.NumberFormat(undefined, {minimumFractionDigits: 2, maximumFractionDigits: 2});
    const axisNumbers = new Intl.NumberFormat(undefined, {notation: "compact", maximumFractionDigits: 1});
    const unit = chart.dataset.chartUnit;
    const format = (value, withUnit = true) => (
        withUnit ? numbers.format(value) + (unit ? ` ${unit}` : "") : axisNumbers.format(value)
    );
    if (points.length) {
        const type = chart.dataset.reportChart;
        if (type === "donut") {
            chart.hidden = !donut(body, points, format);
        } else {
            if (type === "bar") rankedBars(body, points, format);
            else timeline(body, points, format, type === "column");
            chart.hidden = false;
        }
    }
}
