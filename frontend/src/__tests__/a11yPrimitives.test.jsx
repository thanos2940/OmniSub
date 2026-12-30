import { useState } from 'react';
import { render, screen, fireEvent, waitFor, act } from '@testing-library/react';
import { MemoryRouter } from 'react-router-dom';
import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest';
import {
    ChoiceGroup,
    CopyText,
    DialogShell,
    Field,
    FileUploadButton,
    Modal,
    Notice,
    PageHeader,
    ProgressBar,
    TabPanel,
    Tabs,
} from '../components/ui';
import { ToastProvider, useToast } from '../context/ToastContext';
import LoadingFallback from '../components/common/LoadingFallback';
import ErrorBoundary from '../components/common/ErrorBoundary';
import { copyText } from '../utils/clipboard';

describe('Wave 2A UI & Accessibility Primitives', () => {
    beforeEach(() => {
        vi.clearAllMocks();
    });

    afterEach(() => {
        vi.restoreAllMocks();
    });

    it('S#32: DialogShell opens modally, focuses [data-autofocus], and respects dirty/onBeforeClose', () => {
        const onClose = vi.fn();
        const onBeforeClose = vi.fn(() => false);

        render(
            <DialogShell open onClose={onClose} onBeforeClose={onBeforeClose} aria-label="Unsaved editor">
                <input data-autofocus="" aria-label="Draft field" />
            </DialogShell>,
        );

        const dialog = screen.getByRole('dialog', { name: 'Unsaved editor' });
        expect(dialog).toHaveAttribute('open');
        expect(screen.getByLabelText('Draft field')).toHaveFocus();

        // Escape triggers onBeforeClose; returning false keeps dialog open
        fireEvent.keyDown(window, { key: 'Escape' });
        expect(onBeforeClose).toHaveBeenCalledTimes(1);
        expect(onClose).not.toHaveBeenCalled();

        // Allowing close invokes onClose
        onBeforeClose.mockReturnValueOnce(true);
        fireEvent.keyDown(window, { key: 'Escape' });
        expect(onClose).toHaveBeenCalledTimes(1);
    });

    it('S#13: PageHeader breadcrumb marks current page, Modal uses h2, and Tabs wire aria-controls to TabPanel', () => {
        function TabHarness() {
            const [tab, setTab] = useState('one');
            return (
                <MemoryRouter>
                    <PageHeader
                        title="Show Name"
                        breadcrumb={[{ label: 'Library', to: '/' }, { label: 'Show Name' }]}
                    />
                    <Tabs
                        idPrefix="demo"
                        value={tab}
                        onChange={setTab}
                        tabs={[
                            { id: 'one', label: 'First' },
                            { id: 'two', label: 'Second' },
                        ]}
                    />
                    <TabPanel idPrefix="demo" tabId={tab}>
                        <p>Active: {tab}</p>
                    </TabPanel>
                    <Modal open title="Details" onClose={vi.fn()}>
                        Body
                    </Modal>
                </MemoryRouter>
            );
        }

        render(<TabHarness />);

        expect(screen.getByText('Show Name', { selector: 'span' })).toHaveAttribute('aria-current', 'page');
        const firstTab = screen.getByRole('tab', { name: 'First' });
        const panel = screen.getByRole('tabpanel');
        expect(firstTab).toHaveAttribute('aria-controls', panel.id);
        expect(panel).toHaveAttribute('aria-labelledby', firstTab.id);

        // Modal title uses h2 (not duplicate h1)
        const modalHeading = screen.getByRole('heading', { name: 'Details', level: 2 });
        expect(modalHeading).toBeInTheDocument();
    });

    it('S#26: Notice maps live roles, ToastProvider uses dual polite/assertive live regions, and copyText falls back to execCommand', async () => {
        vi.useFakeTimers();

        function Trigger() {
            const toast = useToast();
            return (
                <>
                    <button type="button" onClick={() => toast.info('Saved quietly')}>Info</button>
                    <button type="button" onClick={() => toast.error('Server failed')}>Error</button>
                </>
            );
        }

        render(
            <ToastProvider>
                <Trigger />
                <Notice tone="info">Polite notice</Notice>
                <Notice tone="danger">Urgent notice</Notice>
                <Notice tone="info" live="off">Static guidance</Notice>
                <LoadingFallback message="Loading data..." />
            </ToastProvider>,
        );

        expect(screen.getByText('Polite notice').closest('[role="status"]')).toBeInTheDocument();
        expect(screen.getByText('Urgent notice').closest('[role="alert"]')).toBeInTheDocument();
        expect(screen.getByText('Static guidance').closest('[role]')).toBeNull();
        expect(screen.getByText('Loading data...').closest('[role="status"]')).toBeInTheDocument();

        fireEvent.click(screen.getByRole('button', { name: 'Info' }));
        fireEvent.click(screen.getByRole('button', { name: 'Error' }));
        await act(async () => {
            vi.advanceTimersByTime(60);
        });

        const politeRegion = document.querySelector('.sr-only[aria-live="polite"][role="status"]');
        const assertiveRegion = document.querySelector('.sr-only[aria-live="assertive"][role="alert"]');
        expect(politeRegion).toHaveTextContent('Saved quietly');
        expect(assertiveRegion).toHaveTextContent('Server failed');

        vi.useRealTimers();

        // Fallback copyText via execCommand('copy') when navigator.clipboard is unavailable
        const origClipboard = navigator.clipboard;
        Object.defineProperty(navigator, 'clipboard', { value: undefined, configurable: true });
        document.execCommand = vi.fn(() => true);
        const ok = await copyText('http://lan:2945/webhook');
        expect(ok).toBe(true);
        expect(document.execCommand).toHaveBeenCalledWith('copy');

        // CopyText populates pre-mounted polite live region
        const { container: copyContainer } = render(<CopyText text="http://lan:2945/webhook" label="webhook URL" />);
        fireEvent.click(screen.getByRole('button', { name: 'Copy webhook URL' }));
        await waitFor(() => {
            expect(copyContainer.querySelector('[role="status"]')).toHaveTextContent('Copied webhook URL');
        });
        Object.defineProperty(navigator, 'clipboard', { value: origClipboard, configurable: true });
    });

    it('S#26: ErrorBoundary exposes role="alert" and supports standalone main + headingAs', () => {
        const consoleErr = vi.spyOn(console, 'error').mockImplementation(() => {});
        function Boom() {
            throw new Error('Crash!');
        }
        render(
            <ErrorBoundary title="Fatal" standalone headingAs="h1">
                <Boom />
            </ErrorBoundary>,
        );
        expect(screen.getByRole('main')).toBeInTheDocument();
        expect(screen.getByRole('alert')).toBeInTheDocument();
        expect(screen.getByRole('heading', { name: 'Fatal', level: 1 })).toBeInTheDocument();
        consoleErr.mockRestore();
    });

    it('S#22: Field render-prop links aria-invalid and aria-describedby; ProgressBar exposes label', () => {
        render(
            <>
                <Field label="URL base" htmlFor="u-base" error="Bad segment">
                    {(props) => <input {...props} />}
                </Field>
                <ProgressBar value={50} max={100} label="Episode 1 translation progress" />
            </>,
        );

        const input = screen.getByLabelText('URL base');
        expect(input).toHaveAttribute('aria-invalid', 'true');
        expect(input).toHaveAccessibleDescription('Bad segment');

        const pb = screen.getByRole('progressbar', { name: 'Episode 1 translation progress' });
        expect(pb).toHaveAttribute('aria-valuenow', '50');
    });

    it('S#15: ChoiceGroup segmented & cards use native radios and FileUploadButton uses sr-only file input', () => {
        const onChange = vi.fn();
        const onUpload = vi.fn();
        render(
            <>
                <ChoiceGroup
                    ariaLabel="Priority"
                    variant="segmented"
                    value="normal"
                    onChange={onChange}
                    options={[
                        { id: 'high', label: 'High' },
                        { id: 'normal', label: 'Normal' },
                    ]}
                />
                <FileUploadButton accept=".srt" onChange={onUpload}>
                    Upload subtitles
                </FileUploadButton>
            </>,
        );

        const highRadio = screen.getByRole('radio', { name: 'High' });
        const normalRadio = screen.getByRole('radio', { name: 'Normal' });
        expect(normalRadio).toBeChecked();
        fireEvent.click(highRadio);
        expect(onChange).toHaveBeenCalledWith('high');

        const fileInput = screen.getByLabelText('Upload subtitles');
        expect(fileInput).toHaveAttribute('type', 'file');
        expect(fileInput).toHaveClass('sr-only');
    });
});
