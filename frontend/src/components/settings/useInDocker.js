import { useEffect, useState } from 'react';
import { api } from '../../api';

// Whether the server runs in the Docker image. `status` is the answer of GET /api/system/status the Settings page
// already has (null when it could not be read); a section shown on its own passes nothing, and then it is asked for here.
export default function useInDocker(status) {
    const [asked, setAsked] = useState(null);
    const standalone = status === undefined;
    useEffect(() => {
        if (!standalone) return;
        api.getSystemStatus().then(res => setAsked(res.data)).catch(() => {});
    }, [standalone]);
    return (standalone ? asked : status)?.supervisor === 'docker';
}
