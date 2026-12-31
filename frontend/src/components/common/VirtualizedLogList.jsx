import { forwardRef, useCallback, useEffect, useRef } from 'react';
import { useVirtualizer } from '@tanstack/react-virtual';

const DEFAULT_ESTIMATE_SIZE = 20;
const DEFAULT_OVERSCAN = 15;
const DEFAULT_FALLBACK_HEIGHT = 480;
const DEFAULT_SMALL_LIST_THRESHOLD = 50;

const renderText = (item) => item.text;

// Shared virtualized log viewer used by LogsPanel, QueueLogsModal and AgentRunnerPanel.
// Renders small lists directly for zero-overhead DOM queries, and windows large lists
// with @tanstack/react-virtual using dynamic height measurement for wrapped lines.
// `renderItem(item)` draws a row's content when it is more than `item.text`.
const VirtualizedLogList = forwardRef(function VirtualizedLogList(
    {
        items,
        wrap = true,
        className = '',
        rowClassName = '',
        emptyState = null,
        renderItem = renderText,
        estimateSize = DEFAULT_ESTIMATE_SIZE,
        overscan = DEFAULT_OVERSCAN,
        fallbackHeight = DEFAULT_FALLBACK_HEIGHT,
        smallListThreshold = DEFAULT_SMALL_LIST_THRESHOLD,
        onScroll,
        ...rest
    },
    forwardedRef,
) {
    const scrollRef = useRef(null);
    const setScrollEl = useCallback((node) => {
        scrollRef.current = node;
        if (typeof forwardedRef === 'function') forwardedRef(node);
        else if (forwardedRef) forwardedRef.current = node;
    }, [forwardedRef]);

    const shouldVirtualize = items.length > smallListThreshold;

    const observeElementRect = useCallback((instance, cb) => {
        const element = instance.scrollElement;
        if (!element) return undefined;

        const emit = () => {
            const rect = element.getBoundingClientRect();
            const width = rect.width > 0 ? rect.width : 800;
            const height = rect.height > 0 ? rect.height : fallbackHeight;
            cb({ width, height });
        };

        emit();

        if (typeof ResizeObserver === 'undefined') return undefined;
        const observer = new ResizeObserver(() => emit());
        observer.observe(element);
        return () => observer.disconnect();
    }, [fallbackHeight]);

    const measureElement = useCallback((element) => {
        const height = element?.getBoundingClientRect?.().height;
        return height > 0 ? height : estimateSize;
    }, [estimateSize]);

    const virtualizer = useVirtualizer({
        count: shouldVirtualize ? items.length : 0,
        getScrollElement: () => scrollRef.current,
        estimateSize: () => estimateSize,
        overscan,
        initialRect: { width: 800, height: fallbackHeight },
        observeElementRect,
        measureElement,
    });

    useEffect(() => {
        if (shouldVirtualize) {
            virtualizer.measure();
        }
    }, [wrap, shouldVirtualize, virtualizer]);

    const rowExtra = rowClassName ? ` ${rowClassName}` : '';

    return (
        <div ref={setScrollEl} onScroll={onScroll} className={className} {...rest}>
            {items.length === 0 ? (
                emptyState
            ) : !shouldVirtualize ? (
                items.map((item, i) => (
                    <div
                        key={i}
                        data-log-line
                        className={`${wrap ? 'whitespace-pre-wrap break-words' : 'whitespace-pre'}${rowExtra} ${item.className}`}
                    >
                        {renderItem(item)}
                    </div>
                ))
            ) : (
                <div style={{ height: `${virtualizer.getTotalSize()}px`, width: '100%', position: 'relative' }}>
                    {virtualizer.getVirtualItems().map((virtualRow) => {
                        const item = items[virtualRow.index];
                        return (
                            <div
                                key={virtualRow.key}
                                data-index={virtualRow.index}
                                data-log-line
                                ref={virtualizer.measureElement}
                                style={{
                                    position: 'absolute',
                                    top: 0,
                                    left: 0,
                                    transform: `translateY(${virtualRow.start}px)`,
                                }}
                                className={`${wrap ? 'w-full whitespace-pre-wrap break-words' : 'min-w-full whitespace-pre'}${rowExtra} ${item.className}`}
                            >
                                {renderItem(item)}
                            </div>
                        );
                    })}
                </div>
            )}
        </div>
    );
});

export default VirtualizedLogList;
