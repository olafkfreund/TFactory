// URL <-> project mapping for /p/:slug[/:view].
import type { Project } from '../shared/types';

export const PROJECT_VIEWS = [
  'tfactory', 'terminals', 'editor', 'context', 'github-issues', 'github-prs',
  'changelog', 'insights', 'worktrees', 'agent-tools', 'skills', 'cloud', 'visual-reports', 'settings',
] as const;
export type ProjectView = (typeof PROJECT_VIEWS)[number];

export type AppRoute =
  | { kind: 'project'; ref: string; view: ProjectView }
  | { kind: 'projects' }
  | { kind: 'preferences' }
  | { kind: 'home' };

export function slugify(name: string, fallback: string): string {
  const slug = name.normalize('NFKD').toLowerCase()
    .replace(/[^a-z0-9]+/g, '-').replace(/^-+|-+$/g, '');
  return slug || fallback;
}

// shortcut: browser-local slug ownership, server-side reservation comes with the #3857 phase 3 registry
const RESERVATIONS = 'tfactory-project-slug-reservations';
type Reservations = Record<string, string | null>;

// No prototype: a slug such as "constructor" must not look reserved.
function reservations(): Reservations {
  const empty = Object.create(null) as Reservations;
  try { return Object.assign(empty, JSON.parse(localStorage.getItem(RESERVATIONS) || '{}')) as Reservations; }
  catch { return empty; }
}

const baseSlug = (project: Project) => (project.slug || slugify(project.name, project.id)).toLowerCase();

// A reference shaped like a project id only ever names that id (#1660).
const ID_SHAPED = /^[0-9a-f]{8}(-[0-9a-f]{4}){3}-[0-9a-f]{12}$/;

// An old name of the project, kept by a rename.
const hasAlias = (project: Project, slug: string) =>
  (project.aliases ?? []).some((alias) => slugify(alias, '') === slug);

export function projectsForBareSlug(projects: Project[], ref: string): Project[] {
  const slug = ref.toLowerCase();
  return projects.filter((project) => baseSlug(project) === slug || hasAlias(project, slug));
}

export function isBareSlugChooser(projects: Project[], ref: string): boolean {
  const slug = ref.toLowerCase();
  if (ID_SHAPED.test(slug)) return false;
  const holders = projects.filter((project) => baseSlug(project) === slug);
  if (holders.length > 1) return true;
  // A server slug is decided by the list alone, never by memory.
  if (holders[0]?.slug) return projectsForBareSlug(projects, slug).length > 1;
  const owner = reservations()[slug];
  // An issued link stays with its project; an old name never overrides it.
  if (typeof owner === 'string') return false;
  const count = projectsForBareSlug(projects, slug).length;
  return count > 1 || (count > 0 && owner === null);
}

export function projectSlugs(projects: Project[]): Map<string, string> {
  const slugs = new Map<string, string>();
  const history = reservations();
  const groups = new Map<string, Project[]>();
  for (const project of projects) {
    const base = baseSlug(project);
    groups.set(base, [...(groups.get(base) || []), project]);
  }
  const used = new Set(projects.map((project) => project.id.toLowerCase()));
  const oldNameOfAnother = (slug: string, id: string) =>
    projects.some((other) => other.id !== id && hasAlias(other, slug));
  for (const [base, group] of groups) {
    if (group.length > 1) history[base] = null;
    else {
      const { id, slug } = group[0];
      const contested = oldNameOfAnother(base, id);
      // A contested slug is not reserved just because the list was loaded.
      // A server slug is the same in every browser, so it wins over memory (#3869),
      // but a clash does not erase the link's earlier owner.
      if (!(base in history) || (slug && (!contested || history[base] === id))) history[base] = contested ? null : id;
    }
  }
  for (const project of [...projects].sort((a, b) => a.id.localeCompare(b.id))) {
    const base = baseSlug(project);
    const withId = `${base}-${project.id.toLowerCase()}`;
    let slug = groups.get(base)?.length === 1 && history[base] === project.id && !used.has(base)
      && !ID_SHAPED.test(base) ? base : withId;
    for (let n = 2; used.has(slug) || oldNameOfAnother(slug, project.id)
      || (slug in history && history[slug] !== project.id); n++) slug = `${withId}-${n}`;
    used.add(slug);
    slugs.set(project.id, slug);
    if (!(slug in history)) history[slug] = project.id;
  }
  try { localStorage.setItem(RESERVATIONS, JSON.stringify(history)); } catch { /* Storage may be unavailable. */ }
  return slugs;
}

export const projectSlug = (projects: Project[], project: Project): string =>
  projectSlugs(projects).get(project.id) ?? project.id;

export function findProjectByRef(projects: Project[], ref: string): Project | undefined {
  const normalized = ref.toLowerCase();
  const byId = projects.find((project) => project.id.toLowerCase() === normalized);
  if (byId) return byId;
  if (ID_SHAPED.test(normalized)) return undefined;
  const slugs = projectSlugs(projects);
  if (isBareSlugChooser(projects, normalized)) return undefined;
  const current = projects.find((project) => slugs.get(project.id)?.toLowerCase() === normalized);
  if (current) return current;
  const owner = reservations()[normalized];
  if (owner) return projects.find((project) => project.id === owner);
  const renamed = projects.filter((project) => hasAlias(project, normalized));
  if (renamed.length) return renamed.length === 1 ? renamed[0] : undefined;
  return projects.find((project) => `${baseSlug(project)}-${project.id}`.toLowerCase() === normalized);
}

export function parseRoute(pathname: string): AppRoute {
  const match = /^\/p\/([^/]+)(?:\/([^/]+))?/.exec(pathname);
  if (match) {
    const view = PROJECT_VIEWS.find((candidate) => candidate === match[2]) ?? 'tfactory';
    let ref = match[1];
    try { ref = decodeURIComponent(ref); } catch { /* Keep malformed references for not-found. */ }
    return { kind: 'project', ref, view };
  }
  if (/^\/projects\/?$/.test(pathname)) return { kind: 'projects' };
  if (/^\/preferences\/?$/.test(pathname)) return { kind: 'preferences' };
  return { kind: 'home' };
}

export const projectPath = (slug: string, view?: ProjectView | string): string =>
  `/p/${encodeURIComponent(slug)}${view && view !== 'tfactory' ? `/${view}` : ''}`;
