// Studio is English: no CJK text in a non-test source file, comments aside. Content that people or models write (agent
// names, answers, explanations) comes from the API and is not source. There is no allowlist: a pattern that has to
// match CJK punctuation in data writes it as a \\u escape.
import { readdirSync, readFileSync } from "node:fs";
import { join, relative } from "node:path";
import ts from "typescript";
import { describe, expect, it } from "vitest";

const SRC = join(process.cwd(), "src");
/** Han, kana, Hangul and Bopomofo letters, CJK punctuation and the full-width forms. */
const CJK = /[\p{Script=Han}\p{Script=Hiragana}\p{Script=Katakana}\p{Script=Hangul}\p{Script=Bopomofo}\u3000-\u303f\uff00-\uffef]/u;

/** The lines of the code tokens (strings, template parts, JSX text, patterns, names) that hold CJK; comments are not tokens. */
function cjkLines(fileName: string, text: string): number[] {
  const source = ts.createSourceFile(fileName, text, ts.ScriptTarget.Latest, true, fileName.endsWith(".tsx") ? ts.ScriptKind.TSX : ts.ScriptKind.TS);
  const lines: number[] = [];
  const visit = (node: ts.Node) => {
    if (ts.isJsxText(node) || ts.isLiteralExpression(node) || ts.isTemplateLiteralToken(node) || ts.isIdentifier(node)) {
      const written = ts.isJsxText(node) ? node.text : node.getText(source);
      const at = written.search(CJK);
      if (at >= 0) lines.push(source.getLineAndCharacterOfPosition((ts.isJsxText(node) ? node.pos : node.getStart(source)) + at).line + 1);
    }
    ts.forEachChild(node, visit);
  };
  visit(source);
  return lines;
}

function sourceFiles(dir: string): string[] {
  return readdirSync(dir, { withFileTypes: true }).flatMap((entry) => {
    const path = join(dir, entry.name);
    if (entry.isDirectory()) return sourceFiles(path);
    return /\.tsx?$/.test(entry.name) && !/\.test\.tsx?$/.test(entry.name) ? [path] : [];
  });
}

describe("Studio's language", () => {
  it("finds CJK in strings, templates, JSX and patterns, and ignores comments", () => {
    const sample = [
      "// \u91cd\u8a66",
      "const a = '\u91cd\u8a66';",
      "const b = `x ${a} \u67e5\u770b`;",
      "/* \u8aaa\u660e */ const c = <p>{/* \u8aaa\u660e */}\u8aaa\u660e</p>;",
      "const d = <p title=\"\uff1a\">ok</p>;",
      "const e = /[\u3002]/;",
      "const f = 'plain \u00b7 text';",
    ].join("\n");
    expect(cjkLines("sample.tsx", sample)).toEqual([2, 3, 4, 5, 6]);
  });

  it("has no CJK text outside comments in any source file", () => {
    const files = sourceFiles(SRC);
    expect(files.length).toBeGreaterThan(300);
    const found = files.flatMap((file) => cjkLines(file, readFileSync(file, "utf8")).map((line) => `${relative(SRC, file)}:${line}`));
    expect(found).toEqual([]);
  });
});
