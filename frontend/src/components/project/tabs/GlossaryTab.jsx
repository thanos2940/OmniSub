import { memo, useCallback, useMemo, useState } from 'react';
import { Link } from 'react-router-dom';
import { Loader2, Sparkles } from 'lucide-react';
import { api } from '../../../api';
import { Button, Card, Notice } from '../../ui';
import GlossaryEditor from '../../GlossaryEditor';
import { NO_SUPPRESSED_TERMS } from '../../glossary/useGlossaryState';
import GlossaryReviewModal from '../../GlossaryReviewModal';
import CharacterProfilesPanel from '../../CharacterProfilesPanel';
import SharedTermsCard from '../SharedTermsCard';
import BootstrapNotice, { bootstrapCaption } from '../BootstrapNotice';
import { useProjectJob } from '../useProjectJob';
import { errorText } from '../../../hooks/useTranslate';

const JOB_TYPES = ['create_glossary', 'enhance_glossary'];
const EMPTY_TERMS = [];

const GlossaryTab = ({ project, projectName, engine, universe, onAiAction, onReload, toast }) => {
    const [isSaving, setIsSaving] = useState(false);
    const [reviewCandidates, setReviewCandidates] = useState(null);

    const agent = engine !== 'model';
    const fallbackGlossary = useMemo(() => ({ show_name: projectName, terms: [] }), [projectName]);
    const glossary = project?.glossary || fallbackGlossary;
    const parentProject = project?.parent_project || null;
    // The project metadata key the backend stores (suppress-terms-batch, PUT /projects/{name}).
    const suppressedTerms = project?.suppressed_terms || NO_SUPPRESSED_TERMS;
    const isEmpty = (glossary.terms || []).length === 0;
    const model = agent ? null : (project?.settings?.glossary_model || null);

    const running = useProjectJob(JOB_TYPES, projectName, {
        onCompleted: (job) => {
            const candidates = job.result?.terms || job.result?.new_terms || [];
            // Agent engine: "build" merges its terms into the glossary itself; only "enhance" returns candidates.
            const needsReview = job.type === 'enhance_glossary' || !agent;
            if (needsReview && candidates.length > 0) {
                setReviewCandidates(candidates);
                toast?.info?.(`${candidates.length} suggested terms. Review them and keep the ones you want.`);
            } else {
                toast?.success?.(job.type === 'create_glossary' ? 'Glossary updated.' : 'No new terms found.');
                onReload?.(true);
            }
        },
        onFailed: (job) => toast?.error?.(job.message || 'The glossary job failed.'),
    });

    const handleSaveGlossary = useCallback(async (newGlossary, globalSave = false, newSuppressed = null) => {
        setIsSaving(true);
        try {
            await api.updateGlossary(projectName, newGlossary, globalSave, newSuppressed !== null ? newSuppressed : suppressedTerms);
            toast?.success?.('Glossary saved.');
            onReload?.(true);
            return true;
        } catch (err) {
            console.error("Failed to save glossary", err);
            toast?.error?.(errorText(err, 'Could not save the glossary.'));
            return false;
        } finally {
            setIsSaving(false);
        }
    }, [projectName, suppressedTerms, toast, onReload]);

    const startBuild = () => onAiAction('create_glossary', model);
    const startEnhance = () => onAiAction('enhance_glossary', model, { data: glossary, enableResearch: !agent });

    const handleMergeCandidates = async (acceptedCandidates) => {
        if (!acceptedCandidates || acceptedCandidates.length === 0) {
            setReviewCandidates(null);
            return;
        }
        const currentTerms = glossary.terms || [];
        const existingNames = new Set(currentTerms.map(t => (t.term || '').toLowerCase()));
        const uniqueAccepted = acceptedCandidates.filter(t => !existingNames.has((t.term || '').toLowerCase()));
        await handleSaveGlossary({ ...glossary, terms: [...uniqueAccepted, ...currentTerms] }, false, suppressedTerms);
        setReviewCandidates(null);
    };

    const buildLabel = agent ? 'Build with agy' : 'Generate with AI';
    const enhanceLabel = agent ? 'Enhance with agy' : 'Enhance with AI';

    return (
        <div className="space-y-4">
            <BootstrapNotice project={project} onBuild={startBuild} building={!!running} buildLabel={buildLabel} />

            {running && (
                <Notice tone="accent" icon={Loader2} title={running.type === 'create_glossary' ? 'Building the glossary…' : 'Looking for new terms…'}
                    actions={<span className="text-xs tabular-nums">{Math.round(running.progress || 0)}%</span>}>
                    {running.message || 'This takes a minute or two. You can leave this page; it carries on.'}
                </Notice>
            )}

            {universe?.is_universe && (
                <SharedTermsCard universe={projectName} overview={universe} onShared={() => onReload?.(true)} toast={toast} />
            )}

            <Card padded={false} title={universe?.is_universe ? 'Universe glossary' : 'Glossary'}
                subtitle={parentProject
                    ? <>Terms marked with a universe come from <Link to={`/project/${encodeURIComponent(parentProject)}?tab=glossary`} className="font-medium text-indigo-600 hover:underline dark:text-indigo-400">{parentProject}</Link> and apply to every title in it. Your own terms win here; share one to give it to them all.</>
                    : universe?.is_universe
                        ? `Every title in this universe uses these terms (${universe.members?.length || 0} titles). A title’s own term wins in its episodes.`
                        : (bootstrapCaption(project) || 'Names and terms the translator must render the same way every time.')}
                actions={(
                    <Button size="sm" variant={isEmpty ? 'primary' : 'secondary'} icon={Sparkles} disabled={!!running} onClick={isEmpty ? startBuild : startEnhance}>
                        {isEmpty ? buildLabel : enhanceLabel}
                    </Button>
                )}>
                <GlossaryEditor
                    embedded
                    glossary={glossary}
                    onSave={handleSaveGlossary}
                    isSaving={isSaving}
                    projectName={projectName}
                    parentProject={parentProject}
                    suppressedTerms={suppressedTerms}
                />
            </Card>

            <CharacterProfilesPanel projectName={projectName} projectSettings={project?.settings} />

            {reviewCandidates && (
                <GlossaryReviewModal
                    isOpen={!!reviewCandidates}
                    onClose={() => setReviewCandidates(null)}
                    newTerms={reviewCandidates}
                    existingTerms={glossary.terms || EMPTY_TERMS}
                    onConfirm={handleMergeCandidates}
                />
            )}
        </div>
    );
};

export default memo(GlossaryTab);
