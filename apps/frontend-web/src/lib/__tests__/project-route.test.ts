import { beforeEach, describe, expect, it, vi } from 'vitest';
import {
  findProjectByRef, isBareSlugChooser, parseRoute, projectPath, projectSlug, projectsForBareSlug, projectSlugs, slugify,
} from '../project-route';
import type { Project } from '../../shared/types';

const project = (id: string, name: string, createdAt: string, slug?: string): Project =>
  ({ id, name, slug, createdAt: new Date(createdAt) }) as Project;

describe('project routes', () => {
  beforeEach(() => localStorage.clear());
  it('normalizes names and falls back to the id', () => {
    expect(slugify('My  Project_1!', 'x')).toBe('my-project-1');
    expect(slugify('Café', 'x')).toBe('cafe');
    expect(slugify('日本', 'abc123')).toBe('abc123');
  });

  it('gives every collision member a case-insensitive id slug and reserves the bare name', () => {
    const older = project('aaaaaaaa-1', 'Demo', '2026-01-01');
    const newer = project('bbbbbbbb-2', 'Demo', '2026-02-01');
    expect(projectSlugs([newer, older]).get(older.id)).toBe('demo-aaaaaaaa-1');
    expect(projectSlug([newer, older], newer)).toBe('demo-bbbbbbbb-2');
    expect(findProjectByRef([older, newer], 'DEMO')).toBeUndefined();
    const reserved = project('c', 'Other', '2026-03-01', 'DEMO');
    expect(projectSlugs([older, reserved]).get(older.id)).toBe('demo-aaaaaaaa-1');
    expect([...projectSlugs([reserved, older])]).toEqual([...projectSlugs([older, reserved])]);
    expect(findProjectByRef([reserved, older], 'demo')).toBeUndefined();
    const collision = project('d', 'Demo bbbbbbbb', '2026-03-01');
    expect(new Set(projectSlugs([older, newer, collision]).values()).size).toBe(3);
  });

  it('always accepts IDs before slugs and never hands an issued slug to another project', () => {
    const canonical = project('a', 'Alpha', '2026-01-01', 'shared');
    const idMatch = project('shared', 'Beta', '2026-01-02');
    const alias = project('c', 'Shared', '2026-01-03', 'other');
    expect(findProjectByRef([alias, idMatch, canonical], 'SHARED')).toBe(idMatch);
    expect(findProjectByRef([alias, idMatch], 'shared')).toBe(idMatch);
    expect(findProjectByRef([alias], 'shared')).toBeUndefined();
    expect(findProjectByRef([canonical], 'A')).toBe(canonical);
    expect(findProjectByRef([canonical], 'missing')).toBeUndefined();
  });

  it('keeps a collision alias after the older twin is removed', () => {
    const older = project('aaaaaaaa-1', 'Demo', '2026-01-01');
    const newer = project('bbbbbbbb-2', 'Demo', '2026-02-01');
    expect(findProjectByRef([older, newer], 'demo-bbbbbbbb-2')).toBe(newer);
    expect(findProjectByRef([newer], 'demo-bbbbbbbb-2')).toBe(newer);
    expect(findProjectByRef([newer], 'demo')).toBeUndefined();
  });

  it('parses routes, defaults unknown views, and round-trips encoded references', () => {
    expect(parseRoute('/p/alpha')).toEqual({ kind: 'project', ref: 'alpha', view: 'tfactory' });
    expect(parseRoute('/p/alpha/cloud')).toEqual({ kind: 'project', ref: 'alpha', view: 'cloud' });
    expect(parseRoute('/p/alpha/visual-reports')).toEqual({ kind: 'project', ref: 'alpha', view: 'visual-reports' });
    expect(parseRoute('/p/alpha/settings')).toEqual({ kind: 'project', ref: 'alpha', view: 'settings' });
    expect(parseRoute('/p/alpha/bogus')).toEqual({ kind: 'project', ref: 'alpha', view: 'tfactory' });
    expect(parseRoute('/p/%E0%A4%A')).toMatchObject({ kind: 'project' });
    expect(parseRoute(projectPath('a b', 'terminals'))).toEqual({ kind: 'project', ref: 'a b', view: 'terminals' });
    expect(projectPath('x', 'tfactory')).toBe('/p/x');
    expect(parseRoute('/projects/')).toEqual({ kind: 'projects' });
    expect(parseRoute('/preferences')).toEqual({ kind: 'preferences' });
    expect(parseRoute('/')).toEqual({ kind: 'home' });
  });
});

// #1660: a renamed project keeps its old link, and no link is guessed.
describe('old names', () => {
  const GONE = '11111111-1111-4111-8111-111111111111';
  const renamed = (id: string, name: string, ...aliases: string[]): Project =>
    ({ ...project(id, name, '2026-01-01'), aliases }) as Project;
  beforeEach(() => localStorage.clear());

  it('opens the project from its old link in a private window', () => {
    const a = renamed('a', 'repo', 'Owner Repo');
    projectSlugs([a]);
    expect(findProjectByRef([a], 'owner-repo')).toBe(a);
  });

  it('opens neither of two projects that share an old name', () => {
    const all = [renamed('a', 'one', 'shared'), renamed('b', 'two', 'shared')];
    expect(findProjectByRef(all, 'shared')).toBeUndefined();
    expect(isBareSlugChooser(all, 'shared')).toBe(true);
  });

  it('opens neither when an old name is also a current one', () => {
    const all = [renamed('a', 'other', 'demo'), renamed('b', 'demo')];
    projectSlugs(all);
    expect(findProjectByRef(all, 'demo')).toBeUndefined();
    expect(isBareSlugChooser(all, 'demo')).toBe(true);
    expect(projectsForBareSlug(all, 'demo')).toEqual(all);
    expect(findProjectByRef(all, projectSlug(all, all[1]))).toBe(all[1]);
  });

  it('keeps a reserved link on its owner, and never passes it on', () => {
    projectSlugs([renamed('a', 'demo')]);
    const a = renamed('a', 'other', 'demo');
    const b = renamed('b', 'demo');
    expect(findProjectByRef([a, b], 'demo')).toBe(a);
    expect(isBareSlugChooser([a, b], 'demo')).toBe(false);
    expect(findProjectByRef([b], 'demo')).toBeUndefined();
    const c = renamed('c', 'third', 'demo');
    expect(findProjectByRef([c], 'demo')).toBeUndefined();
  });

  it('still refuses when the browser storage cannot be written', () => {
    const all = [renamed('a', 'other', 'demo'), renamed('b', 'demo')];
    const write = vi.spyOn(localStorage, 'setItem').mockImplementation(() => { throw new Error('full'); });
    try {
      expect(findProjectByRef(all, 'demo')).toBeUndefined();
      expect(isBareSlugChooser(all, 'demo')).toBe(true);
      expect(projectsForBareSlug(all, 'demo')).toEqual(all);
    } finally {
      write.mockRestore();
    }
  });

  it('never opens anything for a removed id', () => {
    const all = [renamed('b', 'x', GONE)];
    expect(findProjectByRef(all, GONE)).toBeUndefined();
  });

  it('never issues a link that is another project\'s old name', () => {
    const b = renamed('b', 'demo');
    const all = [renamed('a', 'other', 'demo', 'demo-b'), b];
    expect(projectSlug(all, b)).toBe('demo-b-2');
    expect(findProjectByRef(all, 'demo-b')).toBe(all[0]);
    expect(findProjectByRef(all, 'demo-b-2')).toBe(b);
  });

  it('gives a project named like an id a link that opens it', () => {
    const b = renamed('b', GONE);
    expect(projectSlug([b], b)).toBe(`${GONE}-b`);
    expect(findProjectByRef([b], `${GONE}-b`)).toBe(b);
    expect(findProjectByRef([b], GONE)).toBeUndefined();
  });

  it('offers no chooser for a removed id', () => {
    const all = [renamed('a', 'one', GONE), renamed('b', 'two', GONE)];
    expect(isBareSlugChooser(all, GONE)).toBe(false);
  });

  it('follows an old name that is also an object property name', () => {
    const a = renamed('a', 'repo', 'Constructor');
    expect(findProjectByRef([a], 'constructor')).toBe(a);
  });
});

// #3869: an old browser and a new one open the same project for the same address.
describe('a unique server slug wins over browser memory (#3869)', () => {
  const A = 'aaaaaaaa-1111-4111-8111-111111111111';
  const B = 'bbbbbbbb-2222-4222-8222-222222222222';
  const demo = (id: string) => project(id, 'Demo', '2026-01-01', 'demo');
  beforeEach(() => localStorage.clear());
  it.each([['removed twin', [demo(A)]], ['old collision', [demo(A), demo(B)]]])('%s', (_label, before) => {
    projectSlugs(before);
    expect(findProjectByRef([demo(B)], 'demo')?.id).toBe(B);
    expect(projectSlug([demo(B)], demo(B))).toBe('demo');
    expect(isBareSlugChooser([demo(B)], 'demo')).toBe(false);
  });
  it('ignores stale memory when the browser has full storage', () => {
    projectSlugs([demo(A), demo(B)]);
    // On the prototype: jsdom ignores a spy on the storage object itself.
    const write = vi.spyOn(Object.getPrototypeOf(localStorage) as Storage, 'setItem').mockImplementation(() => { throw new Error('full'); });
    try {
      expect(findProjectByRef([demo(B)], 'demo')?.id).toBe(B);
      expect(isBareSlugChooser([demo(B)], 'demo')).toBe(false);
      expect(write).toHaveBeenCalled();
    } finally {
      write.mockRestore();
    }
  });
  it('asks in every browser when another project used the name before', () => {
    projectSlugs([demo(A)]);
    const now = [{ ...project(A, 'Other', '2026-01-01', 'other'), aliases: ['demo'] } as Project, demo(B)];
    expect(findProjectByRef(now, 'demo')).toBeUndefined();
    expect(isBareSlugChooser(now, 'demo')).toBe(true);
  });
  it('opens the old name again once the project that clashed with it is removed', () => {
    projectSlugs([demo(A)]);
    const renamed = { ...project(A, 'Other', '2026-01-01', 'other'), aliases: ['demo'] } as Project;
    projectSlugs([renamed, demo(B)]);
    expect(findProjectByRef([renamed], 'demo')?.id).toBe(A);
    expect(isBareSlugChooser([renamed], 'demo')).toBe(false);
  });
  it('opens a collision link in a new browser after the twin is removed', () => {
    expect(findProjectByRef([demo(B)], `demo-${B}`)?.id).toBe(B);
  });
});
