import { describe, it, expect, beforeEach, afterEach, vi } from 'vitest';
import { act } from 'react';
import { createRoot, type Root } from 'react-dom/client';
import { DndContext } from '@dnd-kit/core';
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { MemoryRouter, useLocation } from 'react-router-dom';
import { useAppStore } from '@/stores/appStore';
import { Sidebar } from './Sidebar';

(globalThis as unknown as { IS_REACT_ACT_ENVIRONMENT: boolean }).IS_REACT_ACT_ENVIRONMENT = true;

vi.mock('./SidebarPlayer', () => ({ SidebarPlayer: () => null }));
vi.mock('@/lib/useBreakpoint', async (original) => ({
  ...(await original<typeof import('@/lib/useBreakpoint')>()),
  useIsMobile: () => false,
}));
vi.mock('@/lib/api', () => ({
  // 'work' has a collection, 'empty' has none. No argument is the library list.
  collectionApi: {
    list: async (id?: string) => (id === 'work' ? [{ id: 'c1', name: 'Briefs' }] : []),
  },
  spaceApi: { list: async () => [{ id: 'work', name: 'Work' }, { id: 'empty', name: 'Empty' }] },
  memoApi: { listPinned: async () => [] },
  systemApi: { stats: async () => ({ total_memos: 3 }) },
  settingsApi: { get: async () => ({}) },
}));

let root: Root | null = null;
let box: HTMLElement;

const Probe = () => <output>{useLocation().pathname}</output>;
const path = () => box.querySelector('output')!.textContent;
const settle = () => act(async () => { await new Promise((r) => setTimeout(r, 20)); });

async function mount(startPath: string) {
  box = document.createElement('div');
  document.body.appendChild(box);
  root = createRoot(box);
  act(() => {
    root!.render(
      <QueryClientProvider client={new QueryClient()}>
        <MemoryRouter initialEntries={[startPath]}>
          <DndContext><Sidebar /></DndContext>
          <Probe />
        </MemoryRouter>
      </QueryClientProvider>,
    );
  });
  await settle();
}

const group = (name: string) =>
  [...box.querySelectorAll<HTMLElement>('.om-space-group')].find(
    (g) => g.querySelector('.om-space-row .om-coll-name')?.textContent === name,
  )!;
const isOpen = (name: string) => !!group(name).querySelector('.om-space-collections');
const click = async (el: Element) => {
  act(() => { el.dispatchEvent(new MouseEvent('click', { bubbles: true })); });
  await settle();
};
const row = (name: string) => group(name).querySelector('.om-space-row')!;
const arrow = (name: string) => group(name).querySelector('.om-space-caret')!;

beforeEach(() => {
  // Newer Node versions shadow jsdom's localStorage with an unusable one.
  const kept = new Map<string, string>();
  vi.stubGlobal('localStorage', {
    getItem: (k: string) => kept.get(k) ?? null,
    setItem: (k: string, v: string) => { kept.set(k, v); },
  });
  useAppStore.setState({ activeSpace: null, activeCollection: null, sidebarCollapsed: false });
});
afterEach(() => {
  act(() => root?.unmount());
  root = null;
  box.remove();
  vi.unstubAllGlobals();
});

describe('collapsing a Space in the sidebar', () => {
  it.each(['Work', 'Empty'])('%s, while you are in it: the arrow folds and unfolds it', async (name) => {
    await mount('/');
    await click(row(name));
    expect(isOpen(name)).toBe(true);
    await click(arrow(name));
    expect(isOpen(name)).toBe(false);
    await click(arrow(name));
    expect(isOpen(name)).toBe(true);
  });

  it.each(['Work', 'Empty'])('%s, on its home page: the row itself folds and unfolds it', async (name) => {
    await mount('/');
    await click(row(name));
    await click(row(name));
    expect(isOpen(name)).toBe(false);
    expect(path()).toBe(`/space/${name.toLowerCase()}`);
    await click(row(name));
    expect(isOpen(name)).toBe(true);
  });

  it('goes back to the Space home from one of its collections, without folding', async () => {
    await mount('/');
    await click(row('Work'));
    await click(group('Work').querySelector('.om-space-coll')!);
    expect(path()).toBe('/space/work/collection/c1');
    await click(row('Work'));
    expect(path()).toBe('/space/work');
    expect(isOpen('Work')).toBe(true);
  });

  it('stays folded after a reload', async () => {
    await mount('/space/work');
    // What SpacePage does once it reads the id from the URL.
    act(() => useAppStore.getState().setActiveSpace('work'));
    await settle();
    expect(isOpen('Work')).toBe(false);
  });

  it('drops down when a Space is entered from another page', async () => {
    await mount('/spaces');
    act(() => useAppStore.getState().setActiveSpace('empty'));
    await settle();
    expect(isOpen('Empty')).toBe(true);
  });
});
