import { ArrowDown, Clock, EyeOff, Flame } from 'lucide-react';
import { ChoiceGroup } from '../ui';

const TIERS = [
    { id: 'high', label: 'High', title: 'High: translated first', icon: Flame, activeClassName: 'bg-badge-warning text-white' },
    { id: 'normal', label: 'Normal', title: 'Normal', icon: Clock, activeClassName: 'bg-indigo-600 text-white' },
    { id: 'low', label: 'Low', title: 'Low: translated last', icon: ArrowDown, activeClassName: 'bg-sky-600 text-white' },
    { id: 'ignored', label: 'Ignored', title: 'Ignored: no automatic translation', icon: EyeOff, activeClassName: 'bg-rose-600 text-white' },
];

// The four priority tiers of a title as one native segmented radio group.
const PriorityControl = ({ value, onChange, disabled }) => (
    <ChoiceGroup
        ariaLabel="Translation priority"
        variant="segmented"
        value={value}
        onChange={onChange}
        disabled={disabled}
        options={TIERS}
    />
);

export default PriorityControl;
