import { useEffect, useState } from 'react';
import { Bot, Check, CheckCircle2, Copy, FileText, Folder, Sparkles, Terminal } from 'lucide-react';
import { Button, Modal, Notice, StatusChip } from '../ui';

// A line to copy: a path or a command, with its own copy button.
function CopyLine({ text, label }) {
    const [copied, setCopied] = useState(false);
    const copy = () => {
        if (!text) return;
        navigator.clipboard?.writeText(text);
        setCopied(true);
        setTimeout(() => setCopied(false), 2000);
    };
    return (
        <div className="flex items-center gap-2 rounded-lg border border-gray-200 bg-gray-50 px-3 py-2 dark:border-gray-700 dark:bg-gray-900">
            <code className="min-w-0 flex-1 truncate font-mono text-xs text-gray-800 dark:text-gray-200" title={text}>{text}</code>
            <button type="button" onClick={copy} aria-label={copied ? 'Copied' : `Copy ${label}`} title={copied ? 'Copied' : `Copy ${label}`}
                className="shrink-0 rounded p-1 text-gray-400 hover:bg-gray-200 hover:text-gray-700 focus:outline-none focus-visible:ring-2 focus-visible:ring-indigo-500 dark:hover:bg-gray-800 dark:hover:text-gray-200">
                {copied ? <Check size={14} aria-hidden="true" /> : <Copy size={14} aria-hidden="true" />}
            </button>
        </div>
    );
}

// An episode (or a batch) claimed for an AI agent working in its own chat (Claude Code, Antigravity): where its
// workspace is, and how the agent takes it from there. Shows when the agent has submitted the translation.
export default function AgentTaskModal({ agentModalData, onClose }) {
    const [submitted, setSubmitted] = useState(null);   // the submission event, once it arrived

    useEffect(() => {
        setSubmitted(null);
        const onSubmitted = (e) => {
            const detail = e.detail || {};
            const sameTask = detail.task_id && detail.task_id === agentModalData?.task_id;
            const sameEpisode = detail.project_name === agentModalData?.project_name
                && (!agentModalData?.episode_name || detail.episode_name === agentModalData?.episode_name);
            if (sameTask || sameEpisode) setSubmitted(detail);
        };
        window.addEventListener('omnisub:agent-submitted', onSubmitted);
        return () => window.removeEventListener('omnisub:agent-submitted', onSubmitted);
    }, [agentModalData]);

    const data = agentModalData || {};
    const isBatch = Boolean(data.is_batch || data.enqueued_count !== undefined || (Array.isArray(data.episodes) && data.episodes.length > 0));
    const alreadyDone = data.status === 'nothing_to_translate';
    const chatPrompt = `/translate-pending ${data.project_name || ''}${!isBatch && data.episode_name ? ` ${data.episode_name}` : ''}`.trim();
    const submitCommand = data.submit_command || `.venv/Scripts/python.exe scripts/agent_task.py submit ${data.task_id || '<task_id>'}`;
    const python = submitCommand.split(' scripts/')[0] || '.venv/Scripts/python.exe';
    const cliCommand = isBatch ? `${python} scripts/agent_task.py next` : submitCommand;

    const title = submitted ? 'Translation submitted' : isBatch ? 'Queued for an AI agent' : 'Claimed for an AI agent';
    const where = [data.project_name, !isBatch && data.episode_name].filter(Boolean).join(' · ');
    const lines = data.units > 0 ? ` · ${data.units} line${data.units === 1 ? '' : 's'}${data.mode === 'gaps' ? ' (missing lines only)' : ''}` : '';

    return (
        <Modal
            open={!!agentModalData}
            onClose={onClose}
            icon={Bot}
            title={title}
            subtitle={`${where}${lines}`}
            width="xl"
            footerStart={data.task_id ? <span>Task <code className="font-mono text-xs">{data.task_id}</code></span> : null}
            footer={<Button onClick={onClose}>Close</Button>}
        >
            <div className="space-y-5 text-sm">
                {submitted && (
                    <Notice tone="success" icon={CheckCircle2} title="Submitted and checked">
                        {submitted.cues_translated
                            ? `${submitted.cues_translated} lines translated, checked and written next to the video.`
                            : 'The agent finished the episode; Omnisub checked it and updated the show.'}
                    </Notice>
                )}

                <p className="text-gray-600 dark:text-gray-300">
                    {alreadyDone ? data.message : isBatch
                        ? <>The episodes of <strong>{data.project_name}</strong> wait for an AI agent working in its own chat (Claude Code, Antigravity). It claims them one by one and translates what is missing; Omnisub checks and exports each one.</>
                        : <>The workspace holds a brief (context, story so far, characters, glossary, style rules) and a work file with only the lines to translate. The agent replaces the English; Omnisub checks it and does the rest.</>}
                </p>

                {data.workspace_dir && (
                    <div className="space-y-2">
                        <div className="flex items-center gap-1.5 text-xs font-medium text-gray-500 dark:text-gray-400"><Folder size={14} aria-hidden="true" /> Workspace</div>
                        <CopyLine text={data.workspace_dir} label="the workspace path" />
                        <div className="grid grid-cols-1 gap-2 sm:grid-cols-2">
                            {[
                                ['BRIEF.md', 'Context, glossary and style rules'],
                                ['translation.txt', `${data.units ? `${data.units} lines · ` : ''}replace the English after "N|"`],
                            ].map(([name, what]) => (
                                <div key={name} className="flex items-center gap-2 rounded-lg border border-gray-200 px-3 py-2 dark:border-gray-700">
                                    <FileText size={15} className="shrink-0 text-indigo-500" aria-hidden="true" />
                                    <div className="min-w-0">
                                        <div className="truncate font-mono text-xs font-semibold text-gray-800 dark:text-gray-200">{name}</div>
                                        <div className="truncate text-xs text-gray-500 dark:text-gray-400">{what}</div>
                                    </div>
                                </div>
                            ))}
                        </div>
                    </div>
                )}

                {isBatch && data.episodes?.length > 0 && (
                    <div className="space-y-2">
                        <div className="text-xs font-medium text-gray-500 dark:text-gray-400">Queued episodes ({data.episodes.length})</div>
                        <div className="flex max-h-32 flex-wrap gap-1.5 overflow-y-auto">
                            {data.episodes.map(ep => <StatusChip key={ep} tone="accent">{ep}</StatusChip>)}
                        </div>
                    </div>
                )}

                {!alreadyDone && !submitted && (
                    <div className="space-y-3">
                        <div className="space-y-1.5">
                            <div className="flex items-center gap-1.5 font-medium text-gray-900 dark:text-white"><Sparkles size={15} className="text-indigo-500" aria-hidden="true" /> In the agent&rsquo;s chat</div>
                            <p className="text-xs text-gray-500 dark:text-gray-400">Open the Omnisub folder in Claude Code or Antigravity and send:</p>
                            <CopyLine text={chatPrompt} label="the chat command" />
                        </div>
                        <div className="space-y-1.5">
                            <div className="flex items-center gap-1.5 font-medium text-gray-900 dark:text-white"><Terminal size={15} className="text-indigo-500" aria-hidden="true" /> In a terminal</div>
                            <p className="text-xs text-gray-500 dark:text-gray-400">
                                {isBatch ? 'Or claim the next episode yourself, from the Omnisub folder:' : 'When translation.txt is done, submit it from the Omnisub folder:'}
                            </p>
                            <CopyLine text={cliCommand} label="the command" />
                        </div>
                    </div>
                )}
            </div>
        </Modal>
    );
}
