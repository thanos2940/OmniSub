// The glossary's term types and genders, spelled the way the server stores them (services/agent_prompts.py
// TERM_TYPES, utils/character_profiles.normalize_gender). Older glossaries and other tools use other spellings
// ("person", "item", "male", "n/a"): they are shown, filtered and edited as their canonical form.

export const TERM_TYPES = ['character', 'location', 'organization', 'object', 'technique', 'other'];

const TYPE_ALIASES = {
    person: 'character', name: 'character', people: 'character',
    place: 'location', item: 'object', artifact: 'object',
    org: 'organization', group: 'organization', faction: 'organization',
};

export const normalizeType = (type) => {
    const t = String(type || '').trim().toLowerCase();
    if (!t) return 'other';
    return TYPE_ALIASES[t] || t;
};

export const typeLabel = (type) => {
    const t = normalizeType(type);
    return t.charAt(0).toUpperCase() + t.slice(1);
};

const GENDER_ALIASES = {
    m: 'masculine', male: 'masculine', man: 'masculine', masculine: 'masculine',
    f: 'feminine', female: 'feminine', woman: 'feminine', feminine: 'feminine',
    n: 'neuter', neuter: 'neuter', neutral: 'neuter',
};

// "" when nothing usable is known (unknown, n/a, empty): shown as "Not set", never guessed.
export const normalizeGender = (gender) => GENDER_ALIASES[String(gender || '').trim().toLowerCase()] || '';
