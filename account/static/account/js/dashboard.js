const dashboard = document.querySelector("[data-dashboard]");
const shortNumber = new Intl.NumberFormat(undefined, {notation: "compact", maximumFractionDigits: 1});
const number = new Intl.NumberFormat(undefined, {maximumFractionDigits: 2});
const percent = new Intl.NumberFormat(undefined, {minimumFractionDigits: 2, maximumFractionDigits: 2});
const money = new Intl.NumberFormat(undefined, {
    style: "currency", currency: dashboard.dataset.currency, currencyDisplay: "code",
    minimumFractionDigits: 2, maximumFractionDigits: 2,
});
const palette = ["green", "amber", "blue", "red", "primary", "steel", "teal", "rose"];

function element(tag, className, content) {
    const node = document.createElement(tag);
    if (className) node.className = className;
    if (content !== undefined) node.textContent = content;
    return node;
}

function svg(tag, attributes, content) {
    const node = document.createElementNS("http://www.w3.org/2000/svg", tag);
    for (const [name, value] of Object.entries(attributes)) node.setAttribute(name, value);
    if (content !== undefined) node.textContent = content;
    return node;
}

function format(value, unit) {
    if (unit === "money") return money.format(value);
    if (unit === "percent") return percent.format(value) + "%";
    return number.format(value);
}

function maximum(values) {
    const largest = Math.max(1, ...values);
    const scale = 10 ** Math.floor(Math.log10(largest));
    return Math.ceil(largest / scale) * scale;
}

function legend(container, items) {
    if (!items.length) return;
    const list = element("ul", "dashboard-legend");
    for (const [label, tone] of items) {
        const item = element("li");
        const swatch = element("span", "dashboard-swatch");
        swatch.dataset.tone = tone;
        item.append(swatch, document.createTextNode(label));
        list.append(item);
    }
    container.append(list);
}

function dataDetails(container, headers, rows) {
    const details = element("details", "dashboard-chart-details");
    const table = element("table", "users-table dashboard-chart-table");
    const head = table.createTHead().insertRow();
    for (const label of headers) {
        const cell = element("th", "", label);
        cell.scope = "col";
        head.append(cell);
    }
    const body = table.createTBody();
    for (const row of rows) {
        const entry = body.insertRow();
        const name = element("th", "", row[0]);
        name.scope = "row";
        entry.append(name);
        for (const value of row.slice(1)) entry.insertCell().textContent = value;
    }
    const scroll = element("div", "dashboard-chart-table-scroll");
    scroll.append(table);
    details.append(element("summary", "", "View data"), scroll);
    container.append(details);
}

function plot(container, draw) {
    const wrapper = element("div", "dashboard-plot");
    const graphic = svg("svg", {"aria-hidden": "true", height: 195});
    wrapper.append(graphic);
    container.append(wrapper);
    let width = 0;
    const refresh = () => {
        const nextWidth = Math.floor(wrapper.clientWidth);
        if (!nextWidth || width === nextWidth) return;
        width = nextWidth;
        graphic.setAttribute("viewBox", "0 0 " + width + " 195");
        graphic.replaceChildren();
        draw(graphic, width);
    };
    refresh();
    new ResizeObserver(refresh).observe(wrapper);
}

function textAt(graphic, x, y, label, anchor = "middle") {
    graphic.append(svg("text", {x, y, "text-anchor": anchor}, label));
}

function line(graphic, x1, y1, x2, y2, className = "dashboard-gridline") {
    graphic.append(svg("line", {x1, y1, x2, y2, class: className}));
}

function axes(graphic, width, ceiling, {right = 12, bottom = 168, count = null} = {}) {
    const left = 41;
    const end = width - right;
    const top = 10;
    const height = bottom - top;
    for (let step = 0; step <= 4; step++) {
        const y = bottom - step * height / 4;
        line(graphic, left, y, end, y);
        textAt(graphic, left - 6, y + 4, shortNumber.format(ceiling * step / 4), "end");
        if (count) textAt(graphic, end + 5, y + 4, shortNumber.format(count * step / 4), "start");
    }
    return {left, end, top, bottom, y: value => bottom - value / ceiling * height, height};
}

function mark(graphic, tag, attributes, tone, label) {
    const node = svg(tag, {...attributes, "data-tone": tone, class: "dashboard-mark"});
    if (label) node.append(svg("title", {}, label));
    graphic.append(node);
}

function timeline(container, rows, unit, series) {
    const hasPayments = series.length === 3;
    const ceiling = maximum(rows.flatMap(([, invoiced, collected]) => [invoiced, collected]));
    const count = Math.max(4, Math.ceil(maximum(rows.map(row => row[3])) / 4) * 4);
    legend(container, series);
    plot(container, (graphic, width) => {
        const grid = axes(graphic, width, ceiling, {right: 36, count});
        const step = (grid.end - grid.left) / rows.length;
        const barWidth = Math.min(22, step * 0.27);
        const points = [];
        rows.forEach(([label, invoice, payment, orders], index) => {
            const x = grid.left + (index + 0.5) * step;
            const bars = hasPayments ? [invoice, payment] : [invoice];
            bars.forEach((value, seriesIndex) => {
                const y = grid.y(value);
                mark(graphic, "rect", {x: x + (seriesIndex - bars.length / 2) * barWidth, y,
                    width: barWidth - 1, height: grid.bottom - y, rx: 2}, series[seriesIndex][1],
                label + " · " + series[seriesIndex][0] + " " + format(value, unit));
            });
            const spacing = Math.max(1, Math.ceil(40 / step));
            if (index % spacing === 0) textAt(graphic, x, 187, label);
            points.push([x, grid.bottom - orders / count * grid.height, label, orders]);
        });
        graphic.append(svg("polyline", {points: points.map(([x, y]) => x + "," + y).join(" "),
            class: "dashboard-trend"}));
        for (const [x, y, label, orders] of points) {
            mark(graphic, "circle", {cx: x, cy: y, r: 3}, "amber", label + " · " + format(orders, "count") + " orders");
        }
    });
    dataDetails(container, ["Quarter", ...series.map(([name]) => name)],
        rows.map(([label, invoice, payment, count]) => [label, format(invoice, unit),
            ...(hasPayments ? [format(payment, unit)] : []), format(count, "count")]));
}

function bars(container, rows, unit, series) {
    const scale = unit === "percent" ? 100 : Math.max(1, ...rows.map(([, value]) => value));
    const list = element("ul", "dashboard-bar-list");
    for (const [label, value] of rows) {
        const item = element("li");
        const track = element("span", "dashboard-bar-track");
        const bar = element("span", "dashboard-bar");
        bar.dataset.tone = series[0][1];
        bar.style.width = (value / scale * 100) + "%";
        track.setAttribute("aria-hidden", "true");
        track.append(bar);
        const name = element("span", "dashboard-bar-name", label);
        name.title = label;
        item.append(name, track, element("strong", "", format(value, unit)));
        list.append(item);
    }
    container.append(list);
}

function donut(container, rows, unit) {
    const total = rows.reduce((sum, [, value]) => sum + value, 0);
    const layout = element("div", "dashboard-donut-layout");
    const ring = element("div", "dashboard-donut");
    const inside = element("div", "dashboard-donut-center");
    inside.append(element("strong", "", shortNumber.format(total)),
        element("span", "", unit === "money" ? dashboard.dataset.currency : "Orders"));
    ring.append(inside);
    ring.setAttribute("aria-label", "Total " + format(total, unit));
    const slices = [];
    const labels = [];
    let start = 0;
    rows.forEach(([label, value], index) => {
        if (!value) return;
        const share = value / total * 100;
        const tone = palette[index % palette.length];
        slices.push("var(--dash-" + tone + ") " + start + "% " + (start + share) + "%");
        labels.push([label + " · " + format(share, "percent"), tone]);
        start += share;
    });
    ring.style.backgroundImage = "conic-gradient(" + slices.join(", ") + ")";
    layout.append(ring);
    legend(layout, labels);
    container.append(layout);
    dataDetails(container, ["Category", "Total", "Share"],
        rows.map(([name, value]) => [name, format(value, unit), format(value / total * 100, "percent")]));
}

function columns(container, rows, unit, series) {
    const stacked = series.some(([label]) => label);
    const ceiling = maximum(rows.map(row => row.slice(1).reduce((sum, value) => sum + value, 0)));
    if (stacked) legend(container, series);
    plot(container, (graphic, width) => {
        const grid = axes(graphic, width, ceiling);
        const step = (grid.end - grid.left) / rows.length;
        const barWidth = Math.min(56, step * 0.57);
        rows.forEach(([label, ...values], index) => {
            const x = grid.left + (index + 0.5) * step;
            let position = 0;
            values.forEach((value, level) => {
                const [name, tone] = series[stacked ? level : index];
                const y = grid.y(position + value);
                const barHeight = grid.y(position) - y;
                position += value;
                if (value > 0) {
                    mark(graphic, "rect", {x: x - barWidth / 2, y, width: barWidth, height: barHeight},
                        tone, [label, name, format(value, unit)].filter(Boolean).join(" · "));
                }
            });
            textAt(graphic, x, 187, label);
            if (!stacked && position > 0) textAt(graphic, x, Math.max(9, grid.y(position) - 5), shortNumber.format(position));
        });
    });
    dataDetails(container, stacked ? ["Year", ...series.map(([label]) => label)] : ["Status", "Invoiced"],
        rows.map(([label, ...values]) => [label, ...values.map(value => format(value, unit))]));
}

function scatter(container, rows, unit, series) {
    const size = Math.max(1, ...rows.map(row => row[3]));
    const xMax = maximum(rows.map(row => row[1]));
    const yMax = maximum(rows.map(row => row[2]));
    const xAverage = rows.reduce((sum, row) => sum + row[1], 0) / rows.length;
    const yAverage = rows.reduce((sum, row) => sum + row[2], 0) / rows.length;
    legend(container, series);
    plot(container, (graphic, width) => {
        const grid = axes(graphic, width, yMax, {right: 23, bottom: 150});
        const x = value => grid.left + value / xMax * (grid.end - grid.left);
        for (let tick = 0; tick <= 4; tick++) {
            const value = xMax * tick / 4;
            textAt(graphic, x(value), 167, shortNumber.format(value));
        }
        textAt(graphic, (grid.left + grid.end) / 2, 190, "Invoiced (" + dashboard.dataset.currency + ")");
        line(graphic, x(xAverage), grid.top, x(xAverage), grid.bottom, "dashboard-average");
        line(graphic, grid.left, grid.y(yAverage), grid.end, grid.y(yAverage), "dashboard-average");
        for (const [name, invoiced, outstanding, count] of rows) {
            const signals = Number(invoiced > xAverage) + Number(outstanding > yAverage);
            mark(graphic, "circle", {cx: x(invoiced), cy: grid.y(outstanding), r: 3 + Math.sqrt(count / size) * 7},
                series[2 - signals][1], name + " · " + format(invoiced, unit) + " invoiced · "
                + format(outstanding, unit) + " outstanding · " + count + " orders");
        }
    });
    dataDetails(container, ["Customer", "Invoiced", "Outstanding", "Orders"],
        rows.map(([name, invoiced, due, count]) => [name, format(invoiced, unit), format(due, unit), format(count, "count")]));
}

function treemap(container, rows) {
    const layout = element("div", "dashboard-treemap");
    const visible = rows.length > 12 ? [...rows.slice(0, 11),
        ["Other warehouses", rows.slice(11).reduce((sum, [, count]) => sum + count, 0)]] : rows;
    const total = rows.reduce((sum, [, count]) => sum + count, 0);

    function tiles(items, sum, x, y, width, height) {
        if (items.length === 1) {
            const [label, value] = items[0];
            const item = element("div", "dashboard-tile");
            const index = visible.indexOf(items[0]);
            item.dataset.tone = ["primary", "blue", "steel", "teal"][index % 4];
            Object.assign(item.style, {left: x + "%", top: y + "%", width: width + "%", height: height + "%"});
            item.title = label + " · " + format(value, "count") + " orders";
            item.append(element("strong", "", label), element("span", "", format(value, "count")));
            layout.append(item);
            return;
        }
        let split = 1;
        let half = items[0][1];
        while (split < items.length - 1 && half + items[split][1] / 2 < sum / 2) {
            half += items[split][1];
            split++;
        }
        const share = half / sum;
        if (width * layout.clientWidth >= height * layout.clientHeight) {
            const edge = width * share;
            tiles(items.slice(0, split), half, x, y, edge, height);
            tiles(items.slice(split), sum - half, x + edge, y, width - edge, height);
        } else {
            const edge = height * share;
            tiles(items.slice(0, split), half, x, y, width, edge);
            tiles(items.slice(split), sum - half, x, y + edge, width, height - edge);
        }
    }

    container.append(layout);
    tiles(visible, total, 0, 0, 100, 100);
    dataDetails(container, ["Warehouse", "Orders", "Share"],
        rows.map(([name, count]) => [name, format(count, "count"), format(count / total * 100, "percent")]));
}

const renderers = {timeline, bars, donut, columns, scatter, treemap};
for (const container of dashboard.querySelectorAll("[data-dashboard-chart]")) {
    const {dashboardChart, chartKey, unit} = container.dataset;
    const rows = JSON.parse(document.getElementById(chartKey).textContent)
        .map(([label, ...values]) => [label, ...values.map(Number)]);
    const series = JSON.parse(document.getElementById(chartKey + "-series").textContent);
    renderers[dashboardChart](container, rows, unit, series);
}
