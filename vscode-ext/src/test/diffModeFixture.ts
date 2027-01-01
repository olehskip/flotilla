import * as assert from "node:assert/strict";
import * as fs from "node:fs";
import * as path from "node:path";

export const dependencyPath = "pyproject.toml";
export const comparisonPath = "comparison.txt";
export const commonDependency = 'dependencies = ["art-normalization[ml]~=0.2.9"]\n';
export const updatedDependency = 'dependencies = ["art-normalization[ml]~=0.3.1"]\n';

/** Commit the same dependency edit independently, with a different second file on each tip. */
export function divergentReviewFixture(repo: string, git: (args: string[]) => string) {
  const write = (file: string, content: string) => fs.writeFileSync(path.join(repo, file), content);
  const commit = (subject: string) => {
    git(["add", "--all"]);
    git(["commit", "-m", subject]);
    return git(["rev-parse", "HEAD"]);
  };

  write(dependencyPath, commonDependency);
  write(comparisonPath, "ancestor version\n");
  write("other.txt", "common content\n");
  const ancestor = commit("common ancestor");
  git(["checkout", "-b", "target"]);
  write(dependencyPath, updatedDependency);
  write(comparisonPath, "target tip version\n");
  write("other.txt", "target other version\n");
  const target = commit("upgrade dependency on target");
  git(["checkout", "main"]);
  write(dependencyPath, updatedDependency);
  write(comparisonPath, "base tip version\n");
  const base = commit("upgrade dependency independently on main");
  assert.notEqual(base, target);
  assert.equal(git(["merge-base", "main", "target"]), ancestor);
  git(["checkout", "target"]);
  return { ancestor, base, target, write, commit };
}
