import { render, screen, within } from '@testing-library/react';
import { describe, expect, it } from 'vitest';
import type { PassagesBlock } from '../extractionApi';
import { ExtractionCoverage, papersUnderFloor, percentOf, relationsUnderTarget, termsUnderTarget } from './PassageCoverage';

const counts = (terms: number, withPassage: number, quoted: number, located: number, rejected: number) => ({
  terms, with_passage: withPassage, quoted, located, rejected, uncovered: terms - withPassage,
});
const block: PassagesBlock = {
  total: counts(20, 16, 10, 6, 3),
  papers: { 'good.pdf': counts(10, 10, 8, 2, 0), 'weak.pdf': counts(10, 6, 2, 4, 3) },
};

describe('ExtractionCoverage', () => {
  it('computes percentages, the papers under the 80% floor and the run totals under 90% and 50%', () => {
    expect(percentOf(6, 10)).toBe(60);
    expect(percentOf(0, 0)).toBeNull();
    expect(papersUnderFloor(block)).toEqual([{ name: 'weak.pdf', percent: 60 }]);
    expect(papersUnderFloor({ total: block.total, papers: { 'edge.pdf': counts(10, 8, 8, 0, 0) } })).toEqual([]);   // exactly 80%
    expect(papersUnderFloor({ total: block.total, papers: { 'low.pdf': counts(10, 7, 7, 0, 0) } })).toEqual([{ name: 'low.pdf', percent: 70 }]);
    expect(termsUnderTarget(counts(10, 9, 9, 0, 0))).toBe(false);   // exactly 90%
    expect(termsUnderTarget(counts(10, 8, 8, 0, 0))).toBe(true);
    expect(termsUnderTarget(counts(0, 0, 0, 0, 0))).toBe(false);    // no terms, nothing to judge
    expect(relationsUnderTarget({ ...counts(1, 1, 1, 0, 0), relations: 4, relations_with_evidence: 2 })).toBe(false);   // exactly 50%
    expect(relationsUnderTarget({ ...counts(1, 1, 1, 0, 0), relations: 4, relations_with_evidence: 1 })).toBe(true);
  });

  it('shows terms with text, quoted, located, rejected and uncovered, per paper and in total', () => {
    render(<ExtractionCoverage passages={block} />);
    expect(screen.getByTestId('passages-total')).toHaveTextContent('16 of 20 (80%)');
    const section = screen.getByTestId('run-passages');
    expect(within(section).getAllByText('Quoted')[0].nextSibling).toHaveTextContent('10');
    expect(within(section).getAllByText('Located')[0].nextSibling).toHaveTextContent('6');
    expect(within(section).getAllByText('Sentences rejected')[0].nextSibling).toHaveTextContent('3');
    expect(within(section).getAllByText('Terms without')[0].nextSibling).toHaveTextContent('4');
    const rows = within(screen.getByTestId('passages-papers')).getAllByRole('row');
    expect(rows).toHaveLength(3);   // header and two papers
    expect(rows[2]).toHaveTextContent('weak.pdf');
    expect(rows[2]).toHaveTextContent('6 of 10 (60%)');
  });

  it('warns when the run is under 90% of its terms and names the paper under its 80% floor', () => {
    render(<ExtractionCoverage passages={block} />);
    expect(screen.getByTestId('passages-warning')).toHaveTextContent('Under 90% of the terms have supporting text (16 of 20 (80%)). Find supporting text on this page can add more.');
    expect(screen.getByTestId('papers-warning')).toHaveTextContent("Under 80% of a paper's own terms have supporting text for weak.pdf (60%).");
  });

  it('warns about a weak paper although the run total is fine, and about a weak total although every paper clears its floor', () => {
    const { unmount } = render(<ExtractionCoverage passages={{
      total: counts(40, 37, 37, 0, 0), papers: { 'a.pdf': counts(30, 30, 30, 0, 0), 'b.pdf': counts(10, 7, 7, 0, 0) } }} />);
    expect(screen.queryByTestId('passages-warning')).toBeNull();                    // 37 of 40 is over 90%
    expect(screen.getByTestId('papers-warning')).toHaveTextContent('b.pdf (70%)');   // but b.pdf is under its 80% floor
    unmount();
    render(<ExtractionCoverage passages={{
      total: counts(30, 26, 26, 0, 0), papers: { 'a.pdf': counts(15, 13, 13, 0, 0), 'b.pdf': counts(15, 13, 13, 0, 0) } }} />);
    expect(screen.getByTestId('passages-warning')).toHaveTextContent('Under 90% of the terms have supporting text (26 of 30 (87%))');
    expect(screen.queryByTestId('papers-warning')).toBeNull();                      // both papers are at 87%, over the floor
  });

  it('draws no warning when the run is at or over 90% and every paper is at or over 80%', () => {
    render(<ExtractionCoverage passages={{ total: counts(10, 10, 10, 0, 0), papers: { 'a.pdf': counts(10, 10, 10, 0, 0) } }} />);
    expect(screen.queryByTestId('passages-warning')).toBeNull();
    expect(screen.queryByTestId('papers-warning')).toBeNull();
  });

  it('renders a paper name as plain text', () => {
    const { container } = render(<ExtractionCoverage passages={{ total: block.total, papers: { '<img src=x onerror=1>': counts(1, 0, 0, 0, 0) } }} />);
    expect(container.querySelector('img')).toBeNull();
    expect(screen.getByTestId('papers-warning')).toHaveTextContent('<img src=x onerror=1> (0%)');
  });

  it('shows the relation evidence counts per paper and in total, and warns when the run is under 50%', () => {
    const rel = (relations: number, withEvidence: number, sentences: number) => ({
      relations, relations_with_evidence: withEvidence, evidence_sentences: sentences, relations_without: relations - withEvidence,
    });
    const withRelations: PassagesBlock = {
      total: { ...counts(20, 20, 20, 0, 0), ...rel(10, 4, 6) },
      papers: { 'good.pdf': { ...counts(10, 10, 10, 0, 0), ...rel(6, 3, 5) }, 'thin.pdf': { ...counts(10, 10, 10, 0, 0), ...rel(4, 1, 1) } },
    };
    render(<ExtractionCoverage passages={withRelations} />);
    expect(screen.getByTestId('relations-total')).toHaveTextContent('4 of 10 (40%)');
    expect(screen.getByTestId('run-relation-evidence')).toHaveTextContent('Relation sentences stored6');
    expect(screen.getByTestId('relations-warning')).toHaveTextContent('Under 50% of the relations have a sentence naming both ends (4 of 10 (40%)).');
    expect(within(screen.getByTestId('passages-papers')).getAllByRole('row')[2]).toHaveTextContent('1 of 4 (25%)');
  });

  it('does not warn about relations when the run is at 50% although one paper is below it', () => {
    const rel = (relations: number, withEvidence: number) => ({ relations, relations_with_evidence: withEvidence, evidence_sentences: withEvidence, relations_without: relations - withEvidence });
    render(<ExtractionCoverage passages={{
      total: { ...counts(20, 20, 20, 0, 0), ...rel(10, 5) },
      papers: { 'a.pdf': { ...counts(10, 10, 10, 0, 0), ...rel(6, 5) }, 'thin.pdf': { ...counts(10, 10, 10, 0, 0), ...rel(4, 0) } } }} />);
    expect(screen.queryByTestId('relations-warning')).toBeNull();
  });

  it('draws no relation block for a run without relations (or an older server)', () => {
    render(<ExtractionCoverage passages={block} />);
    expect(screen.queryByTestId('run-relation-evidence')).toBeNull();
    expect(screen.queryByTestId('relations-warning')).toBeNull();
  });
});
