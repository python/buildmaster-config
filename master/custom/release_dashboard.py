import datetime
import inspect
import os
import re
import threading
import time
from functools import cached_property, total_ordering
import enum
from dataclasses import dataclass
import itertools
import urllib.request
import json
from pathlib import Path
from xml.etree import ElementTree

from flask import Flask
from flask import render_template, request, url_for
import jinja2
import humanize

from buildbot.data.resultspec import Filter
from buildbot.data.connector import DataConnector
import buildbot.process.results
from werkzeug.exceptions import ServiceUnavailable

N_BUILDS = 200
MAX_CHANGES = 50

SUPPORTS_INCLUDE_TOTAL = 'include_total' in inspect.signature(DataConnector.get).parameters


# Cache result for 6 minutes. Generating the page is slow and a Python build
# takes at least 5 minutes, a common build takes 10 to 30 minutes.  There is a
# cronjob that forces a refresh every 5 minutes, so all human requests should
# get a cache hit.
CACHE_DURATION = 6 * 60
REFRESH_RETRY_DELAY = 60


BRANCHES_URL = "https://peps.python.org/api/release-cycle.json"


def _gimme_error(func):
    """Debug decorator to turn AttributeError into a different Exception

    jinja2 tends to swallow AttributeError or report it in some place it
    didn't happen. When that's a problem, use this decorator to get
    a usable traceback.
    """
    def decorated(*args, **kwargs):
        try:
            return func(*args, **kwargs)
        except AttributeError as e:
            raise _WrappedAttributeError(f'your error: {e!r}')
    return decorated

class _WrappedAttributeError(Exception): pass


_PRE_BLOCK_RE = re.compile(r"(<pre\b.*?</pre>)", re.DOTALL)


def strip_indentation(html):
    """Remove line indentation and blank lines, except inside <pre> blocks.

    The template is deeply indented for readability, and that indentation
    makes up more than half of the rendered page. Browsers collapse
    whitespace between tags anyway, so this doesn't change how the page
    renders. Only <pre> content is whitespace-sensitive and is left alone.
    """
    parts = _PRE_BLOCK_RE.split(html)
    for i in range(0, len(parts), 2):
        lines = map(str.lstrip, parts[i].split("\n"))
        parts[i] = "\n".join(line for line in lines if line)

    return "\n".join(parts)


class DashboardObject:
    """Base wrapper for a dashboard object.

    Acts as a dict with the info we get (usually) from JSON API.

    All computed information should be cached using @cached_property.
    For a fresh view, discard all these objects and build them again.
    (Computing info on demand means the "for & if" logic in the template
    doesn't need to be duplicated in Python code.)

    Objects are arranged in a tree: every one (except the root) has a parent.
    (Cross-tree references must go through the root.)

    N.B.: In Jinja, mapping keys and attributes are interchangeable.
    Shadow the `info` dict wisely.
    """
    def __init__(self, parent, info):
        self._parent = parent
        self._root = parent._root
        self._info = info

    def __getitem__(self, key):
        return self._info[key]

    def dataGet(self, *args, **kwargs):
        """Call Buildbot API"""
        # Buildbot sets `buildbot_api` as an attribute on the WSGI app,
        # a bit later than we'd like. Get to it dynamically.
        if SUPPORTS_INCLUDE_TOTAL:
            kwargs['include_total'] = False
        return self._root._app.flask_app.buildbot_api.dataGet(*args, **kwargs)

    def __repr__(self):
        return f'<{type(self).__name__} at {id(self)}: {self._info}>'


class DashboardState(DashboardObject):
    """The root of our abstraction, a bit special.
    """
    def __init__(self, app):
        self._root = self
        self._app = app
        super().__init__(self, {})
        self._tiers = {}

    @cached_property
    def builders(self):
        active_builderids = set()
        for worker in self.workers:
            for cnf in worker["configured_on"]:
                active_builderids.add(cnf["builderid"])
        return [
            Builder(self, info)
            for info in self.dataGet("/builders")
            if info["builderid"] in active_builderids
        ]

    @cached_property
    def workers(self):
        return [Worker(self, info) for info in self.dataGet("/workers")]

    @cached_property
    def branches(self):
        branches = []
        for version, info in self._app.branch_info.items():
            if info['status'] == 'end-of-life':
                continue
            if info['branch'] == 'main':
                tag = '3.x'
            else:
                tag = version
            branches.append(Branch(self, {
                **info, 'version': version, 'tag': tag
            }))
        return branches

    @cached_property
    def _no_branch(self):
        return Branch(self, {'tag': 'no-branch'})

    @cached_property
    def tiers(self):
        tiers = [Tier(self, {'tag': f'tier-{n}'}) for n in range(1, 4)]
        tiers.append(self._no_tier)
        return tiers

    @cached_property
    def _no_tier(self):
        # Hack: 'tierless' sorts after 'tier-#' alphabetically,
        # so we don't need to use numeric priority to sort failures by tier
        return Tier(self, {'tag': 'tierless'})

    @cached_property
    def now(self):
        return datetime.datetime.now(tz=datetime.timezone.utc)


def cached_sorted_property(func=None, /, **sort_kwargs):
    """Like cached_property, but calls sorted() on the value

    This is sometimes used just to turn a generator into a list, as the
    Jinja template generally likes to know if sequences are empty.
    """
    def decorator(func):
        def wrapper(*args, **kwargs):
            return sorted(func(*args, **kwargs), **sort_kwargs)
        return cached_property(wrapper)
    if func:
        return decorator(func)
    return decorator


@total_ordering
class Builder(DashboardObject):
    @cached_property
    def builds(self):
        endpoint = ("builders", self["builderid"], "builds")
        infos = self.dataGet(
            endpoint,
            limit=N_BUILDS,
            order=["-complete_at"],
            filters=[Filter("complete", "eq", ["True"])],
        )
        return [Build(self, info) for info in infos]

    @cached_property
    def tags(self):
        return frozenset(self["tags"])

    @cached_property
    def branch(self):
        for branch in self._parent.branches:
            if branch.tag in self.tags:
                return branch
        return self._parent._no_branch

    @cached_property
    def tier(self):
        for tier in self._parent.tiers:
            if tier.tag in self.tags:
                return tier
        return self._parent._no_tier

    @cached_property
    def is_stable(self):
        return 'stable' in self.tags

    @cached_property
    def is_release_blocking(self):
        return self.tier.value in (1, 2)

    def __lt__(self, other):
        return self["name"] < other["name"]

    def iter_interesting_builds(self):
        """Yield builds except unfinished/skipped/interrupted ones"""
        for build in self.builds:
            if build["results"] in (
                buildbot.process.results.SUCCESS,
                buildbot.process.results.WARNINGS,
                buildbot.process.results.FAILURE,
            ):
                yield build

    @cached_sorted_property()
    def problems(self):
        latest_build = None
        for build in self.iter_interesting_builds():
            latest_build = build
            break

        if not latest_build:
            yield NoBuilds(self)
            return
        elif latest_build["results"] == buildbot.process.results.WARNINGS:
            yield BuildWarning(latest_build)
        elif latest_build["results"] == buildbot.process.results.FAILURE:
            first_failing_build = None
            for build in self.iter_interesting_builds():
                if build["results"] == buildbot.process.results.FAILURE:
                    first_failing_build = build
                elif build["results"] == buildbot.process.results.SUCCESS:
                    break
            else:
                # Didn't find a successful build; end of the failing streak
                # is unknown.
                first_failing_build = None
            yield BuildFailure(latest_build, first_failing_build)

        if not self.connected_workers:
            yield BuilderDisconnected(self)

    @cached_sorted_property
    def connected_workers(self):
        for worker in self._root.workers:
            if worker["connected_to"]:
                for cnf in worker["configured_on"]:
                    if cnf["builderid"] == self["builderid"]:
                        yield worker

class Worker(DashboardObject):
    pass  # The JSON is fine! :)

@total_ordering
class _BranchTierBase(DashboardObject):
    """Base class for Branch and Tag"""
    # Branches have several kinds of names:
    # 'tag': '3.x' (used as key)
    # 'version': '3.14'
    # 'branch': 'main'
    # To prevent confusion, there's no 'name'

    @cached_property
    def tag(self):
        return self["tag"]

    def __hash__(self):
        return hash(self.tag)

    def __eq__(self, other):
        if isinstance(other, str):
            return self.tag == other
        return self.sort_key == other.sort_key

    def __lt__(self, other):
        return self.sort_key < other.sort_key

    def __str__(self):
        return self.tag

@total_ordering
class Branch(_BranchTierBase):
    @cached_property
    def sort_key(self):
        if self.tag.startswith("3."):
            try:
                return (1, int(self.tag[2:]))
            except ValueError:
                return (2, 99)
        return (0, 0)

    @cached_property
    def title(self):
        if self.tag == '3.x':
            return 'main'
        return self.tag

    @cached_sorted_property()
    def problems(self):
        problems = []
        for builder in self.builders:
            if builder.problems:
                problems.extend(builder.problems)
            else:
                problems.append(NoProblem(builder))
        return problems

    @cached_sorted_property()
    def builders(self):
        for builder in self._root.builders:
            if builder.branch == self:
                yield builder

    @cached_property
    def featured_problem(self):
        try:
            return self.problems[0]
        except IndexError:
            if self.builders:
                return NoProblem()
            else:
                return NoBuilds()

    def get_grouped_problems(self):
        def key(problem):
            return problem.description
        for d, problems in itertools.groupby(self.problems, key):
            yield d, list(problems)


class Tier(_BranchTierBase):
    @cached_property
    def value(self):
        if self.tag.startswith("tier-"):
            try:
                return int(self.tag[5:])
            except ValueError:
                pass
        return 99

    @cached_property
    def title(self):
        return self.tag.title()

    @cached_property
    def sort_key(self):
        return self.value

    @cached_property
    def is_release_blocking(self):
        return self.value in {1, 2}


class Build(DashboardObject):
    @cached_property
    def builder(self):
        assert self._parent["builderid"] == self["builderid"]
        return self._parent

    @cached_property
    def changes(self):
        infos = self.dataGet(
            ("builds", self["buildid"], "changes"),
            limit=MAX_CHANGES,
        )
        if len(infos) == MAX_CHANGES:
            # Buildbot lists changes since the last *successful* build,
            # so in a failing streak the list can get very big.
            # When this happens, it's probably better to pretend we don't have
            # any info (which we'll also get when information is
            # scrubbed after some months)
            return []
        return [Change(self, info) for info in infos]

    @cached_property
    def started_at(self):
        started_at = self["started_at"]
        if isinstance(started_at, datetime.datetime):
            return started_at
        if started_at:
            return datetime.datetime.fromtimestamp(started_at,
                                                   tz=datetime.timezone.utc)

    @cached_property
    def age(self):
        if self["started_at"]:
            return self._root.now - self.started_at

    @cached_property
    def results_symbol(self):
        if self["results"] == buildbot.process.results.FAILURE:
            return '\N{HEAVY BALLOT X}'
        if self["results"] == buildbot.process.results.WARNINGS:
            return '\N{WARNING SIGN}'
        if self["results"] == buildbot.process.results.SUCCESS:
            return '\N{HEAVY CHECK MARK}'
        if self["results"] == buildbot.process.results.SKIPPED:
            return '\N{CIRCLED MINUS}'
        if self["results"] == buildbot.process.results.EXCEPTION:
            return '\N{CIRCLED DIVISION SLASH}'
        if self["results"] == buildbot.process.results.RETRY:
            return '\N{ANTICLOCKWISE OPEN CIRCLE ARROW}'
        if self["results"] == buildbot.process.results.CANCELLED:
            return '\N{CIRCLED TIMES}'
        return str(self["results"])

    @cached_property
    def results_string(self):
        return buildbot.process.results.statusToString(self["results"])

    @cached_property
    def css_color_class(self):
        if self["results"] == buildbot.process.results.SUCCESS:
            return 'success'
        if self["results"] == buildbot.process.results.WARNINGS:
            return 'warning'
        if self["results"] == buildbot.process.results.FAILURE:
            return 'danger'
        return 'unknown'

    @cached_property
    def junit_results(self):
        if not self._root._app.test_result_dir:
            return None

        try:
            filepath = (
                self._root._app.test_result_dir
                / self.builder.branch.tag
                / self.builder["name"]
                / f'build_{self["number"]}.xml'
            ).resolve()

            # Ensure path doesn't escape test_result_dir
            if not filepath.is_relative_to(self._root._app.test_result_dir):
                return None

            if not filepath.is_file():
                return None

            result = JunitResult(self, {})
            with filepath.open('rb') as file:
                for _, element in ElementTree.iterparse(file, events=('end',)):
                    if element.tag == 'testcase':
                        if element.find('error') is not None:
                            result.add(element)
                        element.clear()
                    elif element.tag == 'testsuite':
                        element.clear()

        # We don't have a logger set up, this returns None on common failures
        # (meaning failures won't show on the dashboard).
        # TODO: set up monitoring and log failures (in the whole method).
        except OSError as e:
            return None
        except ElementTree.ParseError as e:
            return None

        return result

    @cached_property
    def duration(self):
        try:
            seconds = (
                self["complete_at"]
                - self["started_at"]
                - self["locks_duration_s"]
            )
        except (KeyError, TypeError):
            return None
        return datetime.timedelta(seconds=seconds)


class JunitResult(DashboardObject):
    def __init__(self, *args):
        super().__init__(*args)
        self.contents = {}
        self.errors = []
        self.error_types = set()

    def add(self, element):
        """Add errors from a XML element.

        JunitResult are arranged in a tree, grouped by test modules, classes
        and methods (i.e. dot-separated parts of the test name).

        JunitError instances are added to the lowest level of the tree.
        They're deduplicated, because we re-run failing tests and often
        get two copies of the same error (with the same traceback).

        Exception type names are added to *all* levels of the tree:
        if the details of a test module/class/methods aren't expanded,
        the dashboard shows exception types from all the hidden failures.
        """
        # Gather all the errors (as dicts), and their exception types
        # (as strings), from *element*.
        # Usually there's only one error per element.
        errors = []
        error_types = set()
        for error_elem in element.iterfind('error'):
            new_error = JunitError(self, {
                **error_elem.attrib,
                'text': error_elem.text,
            })
            errors.append(new_error)
            error_types.add(new_error["type"])

        # Find/add the leaf JunitResult, updating result.error_types for each
        # Result along the way
        result = self
        name_parts = element.attrib.get('name', '??').split('.')
        if name_parts[0] == 'test':
            name_parts.pop(0)
        for part in name_parts:
            result.error_types.update(error_types)
            result = result.contents.setdefault(part, JunitResult(self, {}))

        # Add error details to the leaf
        result.error_types.update(error_types)
        for error in errors:
            if error not in result.errors:
                # De-duplicate, since failing tests are re-run and often fail
                # the same way
                result.errors.extend(errors)


class JunitError(DashboardObject):
    def __eq__(self, other):
        return self._info == other._info


class Change(DashboardObject):
    pass


class Severity(enum.IntEnum):
    # "Headings" and concrete values are all sortable enum items

    NO_INFO = enum.auto()

    NO_PROBLEM = enum.auto()
    disconnected_unstable_builder = enum.auto()
    unstable_warnings = enum.auto()
    unstable_builder_failure = enum.auto()

    TRIVIAL = enum.auto()
    stable_warnings = enum.auto()
    disconnected_stable_builder = enum.auto()
    disconnected_blocking_builder = enum.auto()

    CONCERNING = enum.auto()
    nonblocking_failure = enum.auto()

    BLOCKING = enum.auto()
    release_blocking_failure = enum.auto()

    @cached_property
    def css_color_class(self):
        if self == Severity.NO_INFO:
            return 'none'
        if self >= Severity.BLOCKING:
            return 'danger'
        if self >= Severity.CONCERNING:
            return 'warning'
        return 'success'

    @cached_property
    def symbol(self):
        if self == Severity.NO_INFO:
            return ''
        if self >= Severity.BLOCKING:
            return '\N{HEAVY BALLOT X}'
        if self >= Severity.CONCERNING:
            return '\N{WARNING SIGN}'
        return '\N{HEAVY CHECK MARK}'

    @cached_property
    def releasability(self):
        if self == Severity.NO_INFO:
            return 'N/A'
        if self >= Severity.BLOCKING:
            return 'Unreleasable'
        if self >= Severity.CONCERNING:
            return 'Concern'
        return 'Releasable'


class Problem:
    def __str__(self):
        return self.description

    @cached_property
    def order_key(self):
        return -self.severity, self.description

    def __eq__(self, other):
        return self.order_key == other.order_key

    def __lt__(self, other):
        return self.order_key < other.order_key

    @cached_property
    def severity(self):
        self.severity, self.description = self.get_severity_and_description()
        return self.severity

    @cached_property
    def description(self):
        self.severity, self.description = self.get_severity_and_description()
        return self.description

    @property
    def affected_builds(self):
        return {}


@dataclass
class BuildFailure(Problem):
    """The most recent build failed"""
    latest_build: Build
    first_failing_build: 'Build | None' = None

    def get_severity_and_description(self):
        if not self.builder.is_stable:
            return Severity.unstable_builder_failure, "Unstable build failed"
        if self.builder.is_release_blocking:
            severity = Severity.release_blocking_failure
        else:
            severity = Severity.nonblocking_failure
        description = f"{self.builder.tier.title} build failed"
        return severity, description

    @property
    def builder(self):
        return self.latest_build.builder

    @cached_property
    def affected_builds(self):
        result = {"Latest build": self.latest_build}
        first_failing = self.first_failing_build
        if first_failing and first_failing != self.latest_build:
            result["Breaking build"] = first_failing
        return result


@dataclass
class BuildWarning(Problem):
    """The most recent build warns"""
    build: Build

    def get_severity_and_description(self):
        # Description word order is different from BuildFailure, to tell these
        # apart at a glance
        if not self.builder.is_stable:
            return Severity.unstable_warnings, "Warnings from unstable build"
        severity = Severity.stable_warnings
        description = f"Warnings from {self.builder.tier.title} build"
        return severity, description

    @property
    def builder(self):
        return self.build.builder

    @cached_property
    def affected_builds(self):
        return {"Warning build": self.build}


@dataclass
class BuilderDisconnected(Problem):
    """Builder has no finished builds yet"""
    builder: Builder

    def get_severity_and_description(self):
        if not self.builder.is_stable:
            severity = Severity.disconnected_unstable_builder
            description = "Disconnected unstable builder"
        else:
            description = f"Disconnected {self.builder.tier.title} builder"
            if self.builder.is_release_blocking:
                severity = Severity.disconnected_blocking_builder
            else:
                severity = Severity.disconnected_stable_builder
        for build in self.builder.iter_interesting_builds():
            if build.age and build.age < datetime.timedelta(hours=6):
                description += ' (with recent build)'
                if severity >= Severity.BLOCKING:
                    severity = Severity.CONCERNING
                if severity >= Severity.CONCERNING:
                    severity = Severity.TRIVIAL
            break
        return severity, description


@dataclass
class NoProblem(Problem):
    """Dummy problem"""
    builder: 'Builder | None' = None

    name = "Releasable"

    description = "No problem detected"
    severity = Severity.NO_PROBLEM


@dataclass
class NoBuilds(Problem):
    """Dummy problem"""
    builder: None = None

    name = "Not built"

    description = "No builds"
    severity = Severity.NO_INFO


class ReleaseDashboard:
    # This doesn't get recreated for every render.
    # The Flask app and caches go here.
    def __init__(self, test_result_dir=None):
        self.flask_app = Flask("test", root_path=os.path.dirname(__file__))
        self.cache = None
        self.branch_info = {}

        self.flask_app.jinja_env.add_extension('jinja2.ext.loopcontrols')
        self.flask_app.jinja_env.undefined = jinja2.StrictUndefined

        self.test_result_dir = Path(test_result_dir).resolve()
        self.refresh_lock = threading.Lock()
        self.retry_at = 0

        @self.flask_app.route('/')
        @self.flask_app.route("/index.html")
        def main():
            force_refresh = (
                request.args.get("refresh", "").lower() in {"1", "yes", "true"}
                and request.remote_addr in {'127.0.0.1', '::1'}
                and not request.headers.get('X-Forwarded-For')
            )

            cached = self.cache
            now = time.monotonic()
            if cached is not None and not force_refresh and now <= cached[1]:
                return cached[0]

            if now >= self.retry_at and self.refresh_lock.acquire(blocking=False):
                try:
                    threading.Thread(
                        target=self._refresh,
                        kwargs={'stylesheet_url': url_for('static', filename='dashboard.css')},
                        name='release-dashboard-refresh',
                        daemon=True,
                    ).start()
                except Exception:
                    self.refresh_lock.release()
                    raise

            if cached is not None:
                return cached[0]
            return 'Release status is not yet available. Retry in five seconds.', 503, {'Retry-After': '5'}

        @self.flask_app.template_filter('first_line')
        def first_line(text):
            return text.partition('\n')[0]

        @self.flask_app.template_filter('committer_name')
        def committer_name(text):
            return text.partition(' <')[0]

        @self.flask_app.template_filter('format_datetime')
        def format_timestamp(dt):
            now = datetime.datetime.now(tz=datetime.timezone.utc)
            ago = humanize.naturaldelta(now - dt)
            return f'{dt:%Y-%m-%d %H:%M:%S}, {ago} ago'

        @self.flask_app.template_filter('format_timedelta')
        def format_timedelta(delta):
            return humanize.naturaldelta(delta)

        @self.flask_app.template_filter('short_rm_name')
        def short_rm_name(full_name):
            # DEBT: this assumes the first word of a release manager's name
            # is a good way to call them.
            # When that's no longer true we should put a name in the data.
            return full_name.split()[0]

    def _refresh_branch_info(self):
        try:
            with urllib.request.urlopen(BRANCHES_URL, timeout=2) as file:
                self.branch_info = json.load(file)
        except (OSError, ValueError):
            self.flask_app.logger.warning('Could not refresh release branch data', exc_info=True)
        if not self.branch_info:
            raise ServiceUnavailable('Release branch data is not yet available.', retry_after=5)

    def _refresh(self, stylesheet_url):
        try:
            self._refresh_branch_info()
            with self.flask_app.app_context():
                result = self.get_release_status(stylesheet_url)
            self.cache = (result, time.monotonic() + CACHE_DURATION)
        except Exception:
            self.flask_app.logger.exception('Could not refresh release dashboard')
        finally:
            self.retry_at = time.monotonic() + REFRESH_RETRY_DELAY
            self.refresh_lock.release()

    def get_release_status(self, stylesheet_url):
        state = DashboardState(self)

        return strip_indentation(
            render_template(
                "releasedashboard.html",
                state=state,
                Severity=Severity,
                generated_at=state.now,
                stylesheet_url=stylesheet_url,
            )
        )


def get_release_status_app(buildernames=None, **kwargs):
    return ReleaseDashboard(**kwargs).flask_app
