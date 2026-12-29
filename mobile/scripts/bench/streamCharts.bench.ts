/**
 * Stream chart path benchmark: d3 area + line (curveMonotoneX) for six series of a synthetic
 * 3-hour 1 Hz ride, full resolution vs min/max downsampled to ~2 samples per pixel.
 *
 *   node scripts/bench/streamCharts.bench.ts   (Node 24+: runs the TypeScript directly)
 */
import * as d3 from 'd3';
import { downsampleTargetForWidth, minMaxDownsampleIndices } from '../../src/lib/utils/downsample.ts';

const N = 10_800;
const t = Array.from({ length: N }, (_, i) => i);
const rnd = d3.randomLcg(42);
const series: (number | null)[][] = [
  t.map((i) => 140 + 20 * Math.sin(i / 600) + 6 * (rnd() - 0.5)), // hr
  t.map((i) => 300 + 30 * Math.sin(i / 400) + 20 * (rnd() - 0.5)), // pace
  t.map((i) => 30 + 5 * Math.sin(i / 500) + 3 * (rnd() - 0.5)), // speed
  t.map(() => (rnd() < 0.02 ? null : 85 + 10 * (rnd() - 0.5))), // cadence
  t.map(() => Math.max(0, 220 + 120 * (rnd() - 0.5))), // power
  t.map((i) => 200 + 150 * Math.sin(i / 2000)), // elevation
];

function paths(width: number, downsample: boolean) {
  const innerW = width - 48;
  const xS = d3.scaleLinear().domain([0, N / 60]).range([0, innerW]);
  const out: string[] = [];
  for (const vals of series) {
    const ext = d3.extent(vals.filter((v): v is number => v != null)) as [number, number];
    const yS = d3.scaleLinear().domain(ext).range([100, 0]);
    const idx = downsample
      ? minMaxDownsampleIndices(t, [vals], downsampleTargetForWidth(innerW))
      : t;
    const def = (i: number) => vals[i] != null;
    const area = d3.area<number>().x((i) => xS(t[i] / 60)).y0(100).y1((i) => yS(vals[i]!)).defined(def).curve(d3.curveMonotoneX)(idx)!;
    const line = d3.line<number>().x((i) => xS(t[i] / 60)).y((i) => yS(vals[i]!)).defined(def).curve(d3.curveMonotoneX)(idx)!;
    out.push(area, line);
  }
  return out;
}

function time(fn: () => void, reps = 30): number {
  for (let i = 0; i < 5; i++) fn();
  const samples: number[] = [];
  for (let i = 0; i < reps; i++) {
    const s = performance.now();
    fn();
    samples.push(performance.now() - s);
  }
  return d3.median(samples)!;
}

{
  const rows: string[] = ['| width | mode | median ms (6 series) | path chars | segments |', '|---|---|---|---|---|'];
  for (const w of [390, 1200]) {
    for (const ds of [false, true]) {
      const p = paths(w, ds);
      const r = {
        chars: p.reduce((a, d) => a + d.length, 0),
        segs: p.reduce((a, d) => a + (d.match(/[CL]/g)?.length ?? 0), 0),
      };
      const ms = time(() => paths(w, ds));
      rows.push(`| ${w} | ${ds ? 'downsampled' : 'full'} | ${ms.toFixed(2)} | ${r.chars.toLocaleString('en-US')} | ${r.segs.toLocaleString('en-US')} |`);
    }
  }
  console.log(rows.join('\n'));
}
