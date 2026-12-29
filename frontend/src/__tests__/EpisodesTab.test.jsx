import { Profiler, useCallback, useMemo, useState } from 'react';
import { describe, expect, it, vi } from 'vitest';
import { fireEvent, render, screen, within } from '@testing-library/react';
import { MemoryRouter } from 'react-router-dom';
import EpisodesTab from '../components/project/tabs/EpisodesTab';
import * as episodeUtils from '../components/project/episodeUtils';
import { useEpisodeSelection } from '../hooks/useEpisodeSelection';

function makeEpisode(overrides = {}) {
    return {
        name: 'Show.S01E01.Pilot',
        has_source: true,
        has_media: true,
        translated: false,
        line_count: 350,
        metadata: {
            episode_title: 'Pilot',
            last_translated_at: null,
        },
        ...overrides,
    };
}

function makeLargeEpisodeList(count = 250) {
    return Array.from({ length: count }, (_, i) => {
        const season = Math.floor(i / 25) + 1;
        const epNum = (i % 25) + 1;
        const code = `S${String(season).padStart(2, '0')}E${String(epNum).padStart(2, '0')}`;
        const translated = i < 200;
        return {
            name: `Show.${code}.Episode.${epNum}`,
            has_source: true,
            has_media: true,
            translated,
            line_count: 400,
            metadata: {
                episode_title: `Episode ${epNum}`,
                last_translated_at: translated ? '2026-01-15T12:00:00Z' : null,
            },
        };
    });
}

function renderEpisodesTab({
    episodes,
    initialQueue = new Map(),
    busy = false,
    projectName = 'TestShow',
    onTranslate = vi.fn(),
    onAction = vi.fn(),
    onBulk = vi.fn(),
    onUpload = vi.fn(),
}) {
    function Wrapper() {
        const selection = useEpisodeSelection(episodes);
        const {
            selectedEpisodes, setSelectedEpisodes, toggleEpisode, toggleMultiple, selectAll, clearSelection, invertSelection,
        } = selection;
        const memoSelection = useMemo(() => ({
            selectedEpisodes,
            setSelectedEpisodes,
            toggleEpisode,
            toggleMultiple,
            selectAll,
            clearSelection,
            invertSelection,
            selected: selectedEpisodes,
        }), [selectedEpisodes, setSelectedEpisodes, toggleEpisode, toggleMultiple, selectAll, clearSelection, invertSelection]);

        return (
            <EpisodesTab
                projectName={projectName}
                episodes={episodes}
                selection={memoSelection}
                queue={initialQueue}
                busy={busy}
                onTranslate={onTranslate}
                onAction={onAction}
                onBulk={onBulk}
                onUpload={onUpload}
            />
        );
    }

    const view = render(
        <MemoryRouter>
            <Wrapper />
        </MemoryRouter>
    );
    return { ...view, onTranslate, onAction, onBulk, onUpload };
}

describe('EpisodesTab', () => {
    it('supports single selection and clearing selection', () => {
        const episodes = [
            makeEpisode({ name: 'Show.S01E01.Pilot', metadata: { episode_title: 'Pilot' } }),
            makeEpisode({ name: 'Show.S01E02.Second', metadata: { episode_title: 'Second' } }),
        ];

        renderEpisodesTab({ episodes });

        const cb1 = screen.getByLabelText('Select Show.S01E01.Pilot');
        const cb2 = screen.getByLabelText('Select Show.S01E02.Second');

        expect(cb1).not.toBeChecked();
        expect(screen.queryByText(/selected/)).not.toBeInTheDocument();

        fireEvent.click(cb1);
        expect(cb1).toBeChecked();
        expect(cb2).not.toBeChecked();
        expect(screen.getByText('1 selected')).toBeInTheDocument();

        fireEvent.click(screen.getByRole('button', { name: 'Clear' }));
        expect(cb1).not.toBeChecked();
        expect(screen.queryByText(/selected/)).not.toBeInTheDocument();
    });

    it('supports shift-click range selection both unfiltered and after filtering via visibleRef', () => {
        const episodes = [
            makeEpisode({ name: 'Show.S01E01.Alpha', translated: true, metadata: { episode_title: 'Alpha' } }),
            makeEpisode({ name: 'Show.S01E02.Beta', translated: false, metadata: { episode_title: 'Beta' } }),
            makeEpisode({ name: 'Show.S01E03.Gamma', translated: true, metadata: { episode_title: 'Gamma' } }),
            makeEpisode({ name: 'Show.S01E04.Delta', translated: true, metadata: { episode_title: 'Delta' } }),
        ];

        renderEpisodesTab({ episodes });

        // Filter to Translated only (E01, E03, E04 are visible; E02 is hidden)
        fireEvent.click(screen.getByRole('button', { name: /Translated/ }));
        expect(screen.queryByLabelText('Select Show.S01E02.Beta')).not.toBeInTheDocument();

        fireEvent.click(screen.getByLabelText('Select Show.S01E01.Alpha'));
        fireEvent.click(screen.getByLabelText('Select Show.S01E04.Delta'), { shiftKey: true });

        expect(screen.getByLabelText('Select Show.S01E01.Alpha')).toBeChecked();
        expect(screen.getByLabelText('Select Show.S01E03.Gamma')).toBeChecked();
        expect(screen.getByLabelText('Select Show.S01E04.Delta')).toBeChecked();
        // Hidden episode E02 must NOT be selected because shift-click used the current filtered visible list
        expect(screen.getByText('3 selected')).toBeInTheDocument();

        // Switch back to All and confirm E02 is still unchecked
        fireEvent.click(screen.getByRole('button', { name: /All/ }));
        expect(screen.getByLabelText('Select Show.S01E02.Beta')).not.toBeChecked();
    });

    it('supports season checkboxes with indeterminate state and header select-all', () => {
        const episodes = [
            makeEpisode({ name: 'Show.S01E01.One', metadata: { episode_title: 'One' } }),
            makeEpisode({ name: 'Show.S01E02.Two', metadata: { episode_title: 'Two' } }),
            makeEpisode({ name: 'Show.S02E01.Three', metadata: { episode_title: 'Three' } }),
        ];

        renderEpisodesTab({ episodes });

        const seasonCheckboxes = screen.getAllByLabelText('Select the whole season');
        expect(seasonCheckboxes).toHaveLength(2);
        const [season1Cb, season2Cb] = seasonCheckboxes;
        const headerCb = screen.getByLabelText('Select every episode shown');

        // Select one episode in Season 1 -> Season 1 checkbox becomes indeterminate
        fireEvent.click(screen.getByLabelText('Select Show.S01E01.One'));
        expect(season1Cb.indeterminate).toBe(true);
        expect(season1Cb).not.toBeChecked();
        expect(headerCb.indeterminate).toBe(true);

        // Toggle Season 1 checkbox -> selects all of Season 1
        fireEvent.click(season1Cb);
        expect(season1Cb).toBeChecked();
        expect(season1Cb.indeterminate).toBe(false);
        expect(screen.getByLabelText('Select Show.S01E02.Two')).toBeChecked();
        expect(season2Cb).not.toBeChecked();
        expect(screen.getByText('2 selected')).toBeInTheDocument();

        // Toggle Season 1 checkbox again -> deselects all of Season 1
        fireEvent.click(season1Cb);
        expect(season1Cb).not.toBeChecked();
        expect(screen.queryByText(/selected/)).not.toBeInTheDocument();

        // Header select-all selects every episode across both seasons
        fireEvent.click(headerCb);
        expect(headerCb).toBeChecked();
        expect(season1Cb).toBeChecked();
        expect(season2Cb).toBeChecked();
        expect(screen.getByText('3 selected')).toBeInTheDocument();
    });

    it('computes filter counts accurately and filters by search query and filter chips', () => {
        const episodes = [
            makeEpisode({
                name: 'Show.S01E01.Done',
                translated: true,
                has_source: true,
                metadata: { episode_title: 'Complete Episode', last_translated_at: '2026-01-15T12:00:00Z' },
            }),
            makeEpisode({
                name: 'Show.S01E02.Partial',
                translated: true,
                has_source: true,
                metadata: { episode_title: 'Partial Episode', translation_gaps: { dialogue: 3 } },
            }),
            makeEpisode({
                name: 'Show.S01E03.Running',
                translated: false,
                has_source: true,
                metadata: { episode_title: 'Running Episode' },
            }),
            makeEpisode({
                name: 'Show.S01E04.NoSub',
                translated: false,
                has_source: false,
                line_count: 0,
                has_media: false,
                metadata: { episode_title: 'Missing File' },
            }),
        ];
        const queue = new Map([
            ['Show.S01E03.Running', { phase: 'running', progress: 42 }],
        ]);

        renderEpisodesTab({ episodes, initialQueue: queue });

        expect(within(screen.getByRole('button', { name: /^All/ })).getByText('4')).toBeInTheDocument();
        expect(within(screen.getByRole('button', { name: /^Translated/ })).getByText('2')).toBeInTheDocument();
        expect(within(screen.getByRole('button', { name: /^Missing/ })).getByText('3')).toBeInTheDocument();
        expect(within(screen.getByRole('button', { name: /^In progress/ })).getByText('1')).toBeInTheDocument();
        expect(within(screen.getByRole('button', { name: /^No subtitle file/ })).getByText('1')).toBeInTheDocument();

        // Filter by In progress
        fireEvent.click(screen.getByRole('button', { name: /^In progress/ }));
        expect(screen.getByText('Running Episode')).toBeInTheDocument();
        expect(screen.getByText('42%')).toBeInTheDocument();
        expect(screen.queryByText('Complete Episode')).not.toBeInTheDocument();

        // Back to All and search by title
        fireEvent.click(screen.getByRole('button', { name: /^All/ }));
        fireEvent.change(screen.getByLabelText('Search episodes'), { target: { value: 'partial' } });
        expect(screen.getByText('Partial Episode')).toBeInTheDocument();
        expect(screen.queryByText('Complete Episode')).not.toBeInTheDocument();
    });

    it('invokes row actions (translate, retranslate, overflow menu) and bulk actions', () => {
        const ep1 = makeEpisode({
            name: 'Show.S01E01.Untranslated',
            translated: false,
            has_source: true,
            has_media: true,
            metadata: { episode_title: 'Untranslated' },
        });
        const ep2 = makeEpisode({
            name: 'Show.S01E02.Translated',
            translated: true,
            has_source: true,
            has_media: true,
            metadata: { episode_title: 'Translated', last_translated_at: '2026-01-15T12:00:00Z' },
        });
        const { onTranslate, onAction, onBulk } = renderEpisodesTab({ episodes: [ep1, ep2] });

        fireEvent.click(screen.getByRole('button', { name: 'Translate Show.S01E01.Untranslated' }));
        expect(onTranslate).toHaveBeenCalledWith(['Show.S01E01.Untranslated']);

        fireEvent.click(screen.getByRole('button', { name: 'Retranslate Show.S01E02.Translated' }));
        expect(onAction).toHaveBeenCalledWith('retranslate', ep2);

        // Open row overflow menu and trigger Download subtitle
        fireEvent.click(screen.getByRole('button', { name: 'More actions for Show.S01E02.Translated' }));
        fireEvent.click(screen.getByRole('menuitem', { name: 'Download subtitle' }));
        expect(onAction).toHaveBeenCalledWith('download', ep2);

        // Select an episode and trigger bulk actions
        fireEvent.click(screen.getByLabelText('Select Show.S01E01.Untranslated'));
        fireEvent.click(screen.getByRole('button', { name: 'Translate…' }));
        expect(onBulk).toHaveBeenCalledWith('translate');

        fireEvent.click(screen.getByRole('button', { name: 'Extract…' }));
        expect(onBulk).toHaveBeenCalledWith('extract');

        fireEvent.click(screen.getByRole('button', { name: 'More actions for the selected episodes' }));
        fireEvent.click(screen.getByRole('menuitem', { name: 'Download as ZIP' }));
        expect(onBulk).toHaveBeenCalledWith('download');
    });

    it('mounts a bounded virtual slice, re-renders only affected rows on checkbox toggle and queue tick with zero filter/season churn, and skips work on unrelated parent render (250 episodes)', () => {
        const episodes = makeLargeEpisodeList(250);
        const onRender = vi.fn();
        const codeSpy = vi.spyOn(episodeUtils, 'episodeCode');
        const dateSpy = vi.spyOn(episodeUtils, 'formatDate');
        const filterSpy = vi.spyOn(episodeUtils, 'matchesFilter');
        const seasonSpy = vi.spyOn(episodeUtils, 'seasonNumber');

        function ProfiledParent() {
            const selection = useEpisodeSelection(episodes);
            const {
                selectedEpisodes, setSelectedEpisodes, toggleEpisode, toggleMultiple, selectAll, clearSelection, invertSelection,
            } = selection;
            const memoSelection = useMemo(() => ({
                selectedEpisodes,
                setSelectedEpisodes,
                toggleEpisode,
                toggleMultiple,
                selectAll,
                clearSelection,
                invertSelection,
                selected: selectedEpisodes,
            }), [selectedEpisodes, setSelectedEpisodes, toggleEpisode, toggleMultiple, selectAll, clearSelection, invertSelection]);

            // Place one active running episode inside the initial virtual slice (episodes[1])
            // and one outside the initial slice (episodes[201]).
            const [queue, setQueue] = useState(() => new Map([
                [episodes[1].name, { phase: 'running', progress: 10 }],
                [episodes[201].name, { phase: 'queued', progress: null }],
            ]));
            const [unrelatedTick, setUnrelatedTick] = useState(0);

            const handleTranslate = useCallback(() => {}, []);
            const handleAction = useCallback(() => {}, []);
            const handleBulk = useCallback(() => {}, []);
            const handleUpload = useCallback(() => {}, []);

            return (
                <div>
                    <button
                        type="button"
                        onClick={() => setQueue(new Map([
                            [episodes[1].name, { phase: 'running', progress: 45 }],
                            [episodes[201].name, { phase: 'queued', progress: null }],
                        ]))}
                    >
                        tick-queue
                    </button>
                    <button
                        type="button"
                        onClick={() => setQueue(new Map([
                            [episodes[1].name, { phase: 'running', progress: 45 }],
                            [episodes[201].name, { phase: 'running', progress: 60 }],
                        ]))}
                    >
                        tick-offscreen-queue
                    </button>
                    <button type="button" onClick={() => setUnrelatedTick(t => t + 1)}>
                        unrelated-{unrelatedTick}
                    </button>
                    <Profiler id="episodes-tab" onRender={onRender}>
                        <EpisodesTab
                            projectName="BigShow"
                            episodes={episodes}
                            selection={memoSelection}
                            queue={queue}
                            busy={false}
                            onTranslate={handleTranslate}
                            onAction={handleAction}
                            onBulk={handleBulk}
                            onUpload={handleUpload}
                        />
                    </Profiler>
                </div>
            );
        }

        const { container } = render(
            <MemoryRouter>
                <ProfiledParent />
            </MemoryRouter>
        );

        // Initial mount renders only the bounded virtual slice (fallbackCount=40 includes season headers)
        expect(codeSpy.mock.calls.length).toBeGreaterThan(0);
        expect(codeSpy.mock.calls.length).toBeLessThanOrEqual(40);
        expect(container.querySelector('[data-virtual-spacer="bottom"]')).not.toBeNull();
        expect(screen.getByText('10%')).toBeInTheDocument();

        // 1. Toggle one checkbox -> only 1 Row re-renders
        onRender.mockClear();
        codeSpy.mockClear();
        dateSpy.mockClear();
        filterSpy.mockClear();
        seasonSpy.mockClear();
        const firstCheckbox = container.querySelector(`input[aria-label="Select ${episodes[0].name}"]`);
        expect(firstCheckbox).not.toBeNull();
        fireEvent.click(firstCheckbox);
        expect(codeSpy).toHaveBeenCalledTimes(1);
        expect(dateSpy).toHaveBeenCalledTimes(1);
        expect(filterSpy).toHaveBeenCalledTimes(0);
        expect(seasonSpy).toHaveBeenCalledTimes(0);
        expect(firstCheckbox).toBeChecked();

        // 2. Queue progress tick (new Map with only episodes[1] progress updated) -> only 1 Row re-renders, 0 filter/season calls
        onRender.mockClear();
        codeSpy.mockClear();
        dateSpy.mockClear();
        filterSpy.mockClear();
        seasonSpy.mockClear();
        fireEvent.click(screen.getByText('tick-queue'));
        expect(codeSpy).toHaveBeenCalledTimes(1);
        expect(filterSpy).toHaveBeenCalledTimes(0);
        expect(seasonSpy).toHaveBeenCalledTimes(0);
        expect(screen.getByText('45%')).toBeInTheDocument();

        // 2b. Queue progress tick for an off-screen episode -> 0 Row renders, 0 filter/season calls
        codeSpy.mockClear();
        filterSpy.mockClear();
        seasonSpy.mockClear();
        fireEvent.click(screen.getByText('tick-offscreen-queue'));
        expect(codeSpy).toHaveBeenCalledTimes(0);
        expect(filterSpy).toHaveBeenCalledTimes(0);
        expect(seasonSpy).toHaveBeenCalledTimes(0);

        // 3. Unrelated parent re-render -> 0 Row renders and EpisodesTab bails out
        onRender.mockClear();
        codeSpy.mockClear();
        dateSpy.mockClear();
        filterSpy.mockClear();
        seasonSpy.mockClear();
        fireEvent.click(screen.getByText('unrelated-0'));
        expect(screen.getByText('unrelated-1')).toBeInTheDocument();
        expect(codeSpy).toHaveBeenCalledTimes(0);
        expect(dateSpy).toHaveBeenCalledTimes(0);
        expect(filterSpy).toHaveBeenCalledTimes(0);
        expect(seasonSpy).toHaveBeenCalledTimes(0);
        const unrelatedDuration = onRender.mock.calls.reduce((sum, call) => sum + call[2], 0);
        expect(unrelatedDuration).toBeLessThan(20);

        codeSpy.mockRestore();
        dateSpy.mockRestore();
        filterSpy.mockRestore();
        seasonSpy.mockRestore();
    }, 20000);

    it('virtualizes 300 episodes across 12 seasons, supports scrolling, season collapse, search broadening, and scroll reset', () => {
        const episodes = makeLargeEpisodeList(300);

        function ProjectSwitchWrapper() {
            const [projectName, setProjectName] = useState('SeriesA');
            const selection = useEpisodeSelection(episodes);
            const {
                selectedEpisodes, setSelectedEpisodes, toggleEpisode, toggleMultiple, selectAll, clearSelection, invertSelection,
            } = selection;
            const memoSelection = useMemo(() => ({
                selectedEpisodes,
                setSelectedEpisodes,
                toggleEpisode,
                toggleMultiple,
                selectAll,
                clearSelection,
                invertSelection,
                selected: selectedEpisodes,
            }), [selectedEpisodes, setSelectedEpisodes, toggleEpisode, toggleMultiple, selectAll, clearSelection, invertSelection]);

            return (
                <div>
                    <button type="button" onClick={() => setProjectName('SeriesB')}>switch-project</button>
                    <EpisodesTab
                        projectName={projectName}
                        episodes={episodes}
                        selection={memoSelection}
                        queue={new Map()}
                        busy={false}
                        onTranslate={vi.fn()}
                        onAction={vi.fn()}
                        onBulk={vi.fn()}
                        onUpload={vi.fn()}
                    />
                </div>
            );
        }

        const { container } = render(
            <MemoryRouter>
                <ProjectSwitchWrapper />
            </MemoryRouter>
        );

        const scrollEl = screen.getByTestId('episodes-list-scroll');
        const initialCheckboxes = container.querySelectorAll('input[aria-label^="Select Show."]');
        expect(initialCheckboxes.length).toBeLessThanOrEqual(40);
        expect(screen.queryByLabelText('Select Show.S12E25.Episode.25')).not.toBeInTheDocument();

        // Collapsing Season 1 removes Season 1 episodes and brings Season 2 / Season 3 into the mounted window
        const season1Btn = screen.getByRole('button', { name: 'Season 1' });
        expect(season1Btn).toHaveAttribute('aria-expanded', 'true');
        fireEvent.click(season1Btn);
        expect(season1Btn).toHaveAttribute('aria-expanded', 'false');
        expect(screen.queryByLabelText('Select Show.S01E01.Episode.1')).not.toBeInTheDocument();
        expect(screen.getByText('Season 2')).toBeInTheDocument();

        // Expanding Season 1 restores its episodes cleanly
        fireEvent.click(season1Btn);
        expect(season1Btn).toHaveAttribute('aria-expanded', 'true');
        expect(screen.getByLabelText('Select Show.S01E01.Episode.1')).toBeInTheDocument();

        // Scrolling down mounts later seasons and renders a top virtual spacer
        Object.defineProperty(scrollEl, 'clientHeight', { value: 600, configurable: true });
        scrollEl.scrollTop = 56 * 200;
        fireEvent.scroll(scrollEl);
        expect(container.querySelector('[data-virtual-spacer="top"]')).not.toBeNull();
        expect(screen.queryByLabelText('Select Show.S01E01.Episode.1')).not.toBeInTheDocument();

        // Changing filter resets scrollTop to 0
        fireEvent.click(screen.getByRole('button', { name: /^Translated/ }));
        expect(scrollEl.scrollTop).toBe(0);
        expect(screen.getByLabelText('Select Show.S01E01.Episode.1')).toBeInTheDocument();

        // Switch back to All, narrow search to 1 match, then broaden search to all matches and keep mounted rows bounded
        fireEvent.click(screen.getByRole('button', { name: /^All/ }));
        scrollEl.scrollTop = 56 * 50;
        fireEvent.scroll(scrollEl);
        const searchInput = screen.getByLabelText('Search episodes');
        fireEvent.change(searchInput, { target: { value: 'S12E25' } });
        expect(searchInput).toHaveValue('S12E25');
        expect(scrollEl.scrollTop).toBe(0);
        expect(screen.getByLabelText('Select Show.S12E25.Episode.25')).toBeInTheDocument();

        fireEvent.change(searchInput, { target: { value: '' } });
        expect(searchInput).toHaveValue('');
        const afterBroadenCheckboxes = container.querySelectorAll('input[aria-label^="Select Show."]');
        expect(afterBroadenCheckboxes.length).toBeLessThanOrEqual(40);

        // Changing projectName resets scrollTop to 0
        scrollEl.scrollTop = 56 * 80;
        fireEvent.scroll(scrollEl);
        expect(scrollEl.scrollTop).toBeGreaterThan(0);
        fireEvent.click(screen.getByText('switch-project'));
        expect(scrollEl.scrollTop).toBe(0);
    });

    it('supports season checkbox and Shift+click range selection across off-screen virtualized episodes', () => {
        const episodes = makeLargeEpisodeList(120);
        renderEpisodesTab({ episodes });

        const scrollEl = screen.getByTestId('episodes-list-scroll');
        Object.defineProperty(scrollEl, 'clientHeight', { value: 500, configurable: true });

        // Select Season 1 via its season checkbox (25 episodes)
        const [season1Cb] = screen.getAllByLabelText('Select the whole season');
        fireEvent.click(season1Cb);
        expect(screen.getByText('25 selected')).toBeInTheDocument();

        // Clear, then select episode 0, scroll far down, and Shift+click episode 90
        fireEvent.click(screen.getByRole('button', { name: 'Clear' }));
        fireEvent.click(screen.getByLabelText(`Select ${episodes[0].name}`));
        expect(screen.getByText('1 selected')).toBeInTheDocument();

        // Scroll to episode index 90 (Season 4)
        scrollEl.scrollTop = 56 * 92;
        fireEvent.scroll(scrollEl);

        const ep90Checkbox = screen.getByLabelText(`Select ${episodes[90].name}`);
        fireEvent.click(ep90Checkbox, { shiftKey: true });
        expect(screen.getByText('91 selected')).toBeInTheDocument();
    });

    it('renders OverflowMenu popover outside the virtual scroll container via portal with fixed positioning', () => {
        const ep = makeEpisode({
            name: 'Show.S01E01.Translated',
            translated: true,
            has_source: true,
            has_media: true,
            metadata: { episode_title: 'Translated', last_translated_at: '2026-01-15T12:00:00Z' },
        });
        renderEpisodesTab({ episodes: [ep] });

        const scrollEl = screen.getByTestId('episodes-list-scroll');
        fireEvent.click(screen.getByRole('button', { name: 'More actions for Show.S01E01.Translated' }));
        const menu = screen.getByRole('menu', { name: 'More actions for Show.S01E01.Translated' });
        expect(scrollEl.contains(menu)).toBe(false);
        expect(menu.style.position).toBe('fixed');
    });

    it('still updates a Row when busy, projectName, ep, or queue phase changes', () => {
        const ep = makeEpisode({
            name: 'Show.S01E01.Pilot',
            translated: false,
            has_source: true,
            metadata: { episode_title: 'Pilot' },
        });

        function DynamicWrapper() {
            const selection = useEpisodeSelection([ep]);
            const {
                selectedEpisodes, setSelectedEpisodes, toggleEpisode, toggleMultiple, selectAll, clearSelection, invertSelection,
            } = selection;
            const memoSelection = useMemo(() => ({
                selectedEpisodes,
                setSelectedEpisodes,
                toggleEpisode,
                toggleMultiple,
                selectAll,
                clearSelection,
                invertSelection,
                selected: selectedEpisodes,
            }), [selectedEpisodes, setSelectedEpisodes, toggleEpisode, toggleMultiple, selectAll, clearSelection, invertSelection]);
            const [busy, setBusy] = useState(false);
            const [projectName, setProjectName] = useState('ShowA');
            const [queue, setQueue] = useState(() => new Map());

            return (
                <div>
                    <button type="button" onClick={() => setBusy(true)}>set-busy</button>
                    <button type="button" onClick={() => setProjectName('ShowB')}>set-project</button>
                    <button type="button" onClick={() => setQueue(new Map([[ep.name, { phase: 'extracting', progress: null }]]))}>
                        set-extracting
                    </button>
                    <EpisodesTab
                        projectName={projectName}
                        episodes={[ep]}
                        selection={memoSelection}
                        queue={queue}
                        busy={busy}
                        onTranslate={vi.fn()}
                        onAction={vi.fn()}
                        onBulk={vi.fn()}
                        onUpload={vi.fn()}
                    />
                </div>
            );
        }

        render(<MemoryRouter><DynamicWrapper /></MemoryRouter>);

        const translateBtn = screen.getByRole('button', { name: 'Translate Show.S01E01.Pilot' });
        expect(translateBtn).not.toBeDisabled();
        expect(screen.getByLabelText('Open Show.S01E01.Pilot in the editor')).toHaveAttribute(
            'href',
            '/project/ShowA/episode/Show.S01E01.Pilot'
        );

        fireEvent.click(screen.getByText('set-busy'));
        expect(screen.getByRole('button', { name: 'Translate Show.S01E01.Pilot' })).toBeDisabled();

        fireEvent.click(screen.getByText('set-project'));
        expect(screen.getByLabelText('Open Show.S01E01.Pilot in the editor')).toHaveAttribute(
            'href',
            '/project/ShowB/episode/Show.S01E01.Pilot'
        );

        fireEvent.click(screen.getByText('set-extracting'));
        expect(screen.getByText('Extracting…')).toBeInTheDocument();
    });

    it('formats valid dates consistently with cached Intl.DateTimeFormat and returns empty string for falsy values', () => {
        expect(episodeUtils.formatDate(null)).toBe('');
        expect(episodeUtils.formatDate(undefined)).toBe('');
        const sample = new Date('2026-01-15T12:00:00Z');
        const expected = sample.toLocaleDateString(undefined, { day: 'numeric', month: 'short', year: 'numeric' });
        expect(episodeUtils.formatDate(sample)).toBe(expected);
    });
});
