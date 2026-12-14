import datetime
import re
import shutil
import sys
import tempfile
from pathlib import Path

import streamlit as st

# Must be the first Streamlit call.
st.set_page_config(page_title="Q-Tomate", page_icon="🍅", layout="centered")

BASE_DIR = Path(__file__).parent
sys.path.insert(0, str(BASE_DIR))

import config      # noqa: E402  (shared queue/repo/category settings)
import git_ops     # noqa: E402  (the insertion + git engine)
import github_api  # noqa: E402  (GitHub sign-in, clone, redaction)

# --- Light visual polish (safe, minimal CSS) --------------------------------

st.markdown(
    """
    <style>
    .qtomate-header { display: flex; align-items: baseline; gap: 10px; margin-bottom: 0; }
    .qtomate-header h1 { margin: 0; font-size: 2.2rem; }
    .qtomate-tagline { color: #888; font-size: 0.85rem; font-style: italic; }
    .qtomate-subtitle { color: #888; margin-top: 2px; margin-bottom: 1.2rem; }
    div[data-testid="stExpander"] { border-radius: 10px; }
    div.stButton > button[kind="primary"] { border-radius: 8px; font-weight: 600; }
    footer.qtomate-footer { text-align: center; color: #999; font-size: 0.8rem; margin-top: 2.5rem; }
    </style>
    <div class="qtomate-header">
        <h1>🍅 Q-Tomate</h1>
        <span class="qtomate-tagline">by Satyam</span>
    </div>
    <div class="qtomate-subtitle">Add queues &amp; subscriptions to your YAML configs and ship straight to a PR.</div>
    """,
    unsafe_allow_html=True,
)

# --- Settings (from the app's Secrets) -----------------------------------

try:
    GH = github_api.load_settings(st.secrets["github"])
except github_api.SettingsError as e:
    st.error("This app isn't fully configured yet.")
    st.code(str(e))
    st.caption("Add the missing values under App settings -> Secrets. See DEPLOY.md.")
    st.stop()
except Exception:
    st.error("This app isn't configured yet: no [github] section was found in its Secrets.")
    st.caption("Add it under App settings -> Secrets. See DEPLOY.md and secrets.toml.example.")
    st.stop()

# On the hosted version a "repo path" is simply the GitHub repo, "owner/name".
config.REPO_PATH = GH.repo

# --- Sign in with GitHub -------------------------------------------------


def _sign_in_screen(error=None):
    st.subheader("🔐 Sign in")
    st.write(
        f"Sign in with your GitHub account. You need **write access** to `{GH.repo}` - "
        "your changes are pushed under your own name."
    )
    if error:
        st.error(error)
    st.link_button(
        "Sign in with GitHub",
        github_api.authorize_url(GH, github_api.make_state(GH.state_secret)),
        type="primary",
    )
    st.caption("GitHub opens in a new tab and brings you back here once you approve.")
    st.stop()


if "gh_token" not in st.session_state:
    params = st.query_params
    if "error" in params:
        reason = params.get("error_description") or params.get("error")
        st.query_params.clear()
        _sign_in_screen(f"GitHub sign-in was cancelled or refused: {reason}")
    if "code" in params:
        code, state = params.get("code"), params.get("state", "")
        st.query_params.clear()
        if not github_api.verify_state(state, GH.state_secret):
            _sign_in_screen("That sign-in link has expired or isn't valid. Please sign in again.")
        with st.spinner("Signing you in..."):
            try:
                _token, _user = github_api.sign_in_with_code(GH, code)
            except github_api.GitHubError as e:
                _sign_in_screen(str(e))
        st.session_state["gh_token"] = _token
        st.session_state["gh_user"] = _user
        st.rerun()
    _sign_in_screen()

TOKEN = st.session_state["gh_token"]
USER = st.session_state["gh_user"]

with st.sidebar:
    st.markdown(f"**Signed in as @{USER.get('login')}**")
    st.caption(f"Repo: `{GH.repo}`")
    if st.button("Sign out"):
        st.session_state.pop("gh_token", None)
        st.session_state.pop("gh_user", None)
        st.rerun()
    st.divider()
    st.caption(
        "Templates and the store / country lists are edited in this app's own "
        "GitHub repository (config.py and templates/). The app redeploys automatically."
    )

# --- Dropdown helpers ------------------------------------------------------


def sorted_store_codes(codes):
    """Numeric ascending (so '089' < '267' < '1009'), not plain string sort."""
    def key(code):
        try:
            return (0, int(code))
        except ValueError:
            return (1, code)
    return sorted(codes, key=key)


def sorted_alpha(values):
    """Case-insensitive alphabetical sort."""
    return sorted(values, key=str.upper)


CATEGORY_ICONS = {
    getattr(config, "CATEGORY_INVENTORY_FUM", None): "📦",
    getattr(config, "CATEGORY_INBOUND_OUTBOUND", None): "🚚",
    getattr(config, "CATEGORY_GOODS_MOVEMENT", None): "📋",
}

# --- Load available templates -------------------------------------------

templates_dir = BASE_DIR / config.TEMPLATES_DIR
template_files = sorted(p.name for p in templates_dir.glob("*.txt"))

if not template_files:
    st.error(f"No template files found in '{templates_dir}'. Add some .txt templates first.")
    st.stop()

# --- Form -----------------------------------------------------------------

st.markdown("#### 🗂️ Queue types")
st.caption(
    "Select one or more items to add in this run. Each goes to its configured repo "
    "automatically - if that spans more than one repo, one branch/commit/push (and PR) "
    "is created per repo. Items marked *(subscriptions only)* or *(list entry only)* "
    "add into something that already exists, instead of creating a new queue."
)


def render_template_checkbox(name):
    label = name.replace(".txt", "")
    template_text = (templates_dir / name).read_text(encoding="utf-8")
    if git_ops.is_subscription_template(template_text):
        label += "  (subscriptions only)"
    elif git_ops.is_replace_subscriptions_template(template_text):
        label += "  (⚠️ replaces subscriptions)"
    elif git_ops.is_list_append_template(template_text):
        label += "  (list entry only)"
    return st.checkbox(label, key=f"tpl_{name}")


def _set_checkboxes(names, value):
    for name in names:
        st.session_state[f"tpl_{name}"] = value


# Group templates by their configured category, preserving CATEGORY_ORDER.
# Anything not mapped in config.TEMPLATE_CATEGORIES still shows up (under
# "Uncategorized") instead of silently disappearing.
categorized = {cat: [] for cat in config.CATEGORY_ORDER}
uncategorized = []
for name in template_files:
    cat = config.TEMPLATE_CATEGORIES.get(name)
    if cat in categorized:
        categorized[cat].append(name)
    else:
        uncategorized.append(name)

selected_templates = []

for cat in config.CATEGORY_ORDER:
    names = categorized[cat]
    icon = CATEGORY_ICONS.get(cat, "🔹")
    with st.expander(f"{icon} {cat} ({len(names)})"):
        if not names:
            st.caption("No queue types assigned to this category yet.")
        else:
            btn_col1, btn_col2 = st.columns(2)
            btn_col1.button(
                "☑️ Select all", key=f"selectall_{cat}", use_container_width=True,
                on_click=_set_checkboxes, args=(names, True),
            )
            btn_col2.button(
                "⬜ Clear", key=f"clearall_{cat}", use_container_width=True,
                on_click=_set_checkboxes, args=(names, False),
            )
        for name in names:
            if render_template_checkbox(name):
                selected_templates.append(name)

if uncategorized:
    with st.expander(f"❓ Uncategorized ({len(uncategorized)})"):
        st.caption("These aren't assigned to a category in config.py (TEMPLATE_CATEGORIES) yet.")
        btn_col1, btn_col2 = st.columns(2)
        btn_col1.button(
            "☑️ Select all", key="selectall_uncategorized", use_container_width=True,
            on_click=_set_checkboxes, args=(uncategorized, True),
        )
        btn_col2.button(
            "⬜ Clear", key="clearall_uncategorized", use_container_width=True,
            on_click=_set_checkboxes, args=(uncategorized, False),
        )
        for name in uncategorized:
            if render_template_checkbox(name):
                selected_templates.append(name)

st.markdown("#### 📍 Store, region & country")
col1, col2, col3 = st.columns(3)
with col1:
    store_code = st.selectbox("Store code", sorted_store_codes(config.STORE_CODES), help="The store this addition applies to.")
with col2:
    region = st.selectbox("Region", sorted_alpha(config.REGIONS), help="Substituted wherever {REGION} appears in the template.")
with col3:
    country_code = st.selectbox("Country code", sorted_alpha(config.COUNTRY_CODES), help="Substituted wherever {COUNTRY} appears in the template.")

if not selected_templates:
    st.info("☝️ Select at least one queue type above to see a preview.")
    st.stop()

# --- Render preview for each selected template, with resolved repo --------

items = []  # list of dicts, one per selected template

for name in selected_templates:
    template_path = templates_dir / name
    template_text = template_path.read_text(encoding="utf-8")
    repo_settings = config.get_repo_settings(name)

    if git_ops.is_subscription_template(template_text):
        target_queue_name, body_template = git_ops.parse_subscription_template(template_text)
        target_queue_name = (
            target_queue_name
            .replace("{STORE}", store_code)
            .replace("{REGION}", region)
            .replace("{COUNTRY}", country_code)
        )
        rendered_lines = (
            body_template
            .replace("{STORE}", store_code)
            .replace("{REGION}", region)
            .replace("{COUNTRY}", country_code)
        )
        items.append({
            "name": name,
            "type": "subscription",
            "target_queue_name": target_queue_name,
            "rendered_lines": rendered_lines,
            "template_body": body_template,
            "repo_settings": repo_settings,
        })
    elif git_ops.is_replace_subscriptions_template(template_text):
        target_queue_name, body_template = git_ops.parse_replace_subscriptions_template(template_text)
        target_queue_name = (
            target_queue_name
            .replace("{STORE}", store_code)
            .replace("{REGION}", region)
            .replace("{COUNTRY}", country_code)
        )
        rendered_lines = (
            body_template
            .replace("{STORE}", store_code)
            .replace("{REGION}", region)
            .replace("{COUNTRY}", country_code)
        )
        items.append({
            "name": name,
            "type": "replace_subscriptions",
            "target_queue_name": target_queue_name,
            "rendered_lines": rendered_lines,
            "repo_settings": repo_settings,
        })
    elif git_ops.is_list_append_template(template_text):
        body_template = git_ops.parse_list_append_template(template_text)
        rendered_lines = (
            body_template
            .replace("{STORE}", store_code)
            .replace("{REGION}", region)
            .replace("{COUNTRY}", country_code)
        )
        items.append({
            "name": name,
            "type": "list_line",
            "template_body": body_template,
            "rendered_lines": rendered_lines,
            "repo_settings": repo_settings,
        })
    else:
        rendered_block = (
            template_text
            .replace("{STORE}", store_code)
            .replace("{REGION}", region)
            .replace("{COUNTRY}", country_code)
        )
        items.append({
            "name": name,
            "type": "queue",
            "template_text": template_text,
            "block_text": rendered_block,
            "repo_settings": repo_settings,
        })

# Two different groupings:
# - display_groups: by (repo, file) - purely for showing the preview clearly.
# - exec_groups: by (repo, base_branch, remote) ONLY - this is what actually
#   runs. All items for the same repo MUST go through a single pull/branch/
#   commit/push cycle, even if they touch different files in that repo -
#   otherwise a second pass resets the local branch from main again and the
#   push fails as non-fast-forward.
def display_key(item):
    rs = item["repo_settings"]
    return (rs["repo_path"], rs["yaml_relative_path"])

def exec_key(item):
    rs = item["repo_settings"]
    return (rs["repo_path"], rs["base_branch"], rs["remote"])

display_groups = {}
for item in items:
    display_groups.setdefault(display_key(item), []).append(item)

exec_groups = {}
for item in items:
    exec_groups.setdefault(exec_key(item), []).append(item)

TYPE_ICONS = {"queue": "🆕", "subscription": "📝", "list_line": "➕", "replace_subscriptions": "⚠️"}

st.markdown("#### 🔍 Preview")
for (repo_path, yaml_relative_path), group_items in display_groups.items():
    with st.container(border=True):
        st.markdown(f"**📁 Repo:** `{repo_path}`  \n**📄 File:** `{yaml_relative_path}`")
        for item in group_items:
            icon = TYPE_ICONS.get(item["type"], "🔹")
            with st.expander(f"{icon} {item['name'].replace('.txt', '')}", expanded=(len(items) == 1)):
                if item["type"] == "subscription":
                    st.caption(f"Adding to existing queue: `{item['target_queue_name']}`")
                    st.code(item["rendered_lines"], language="yaml")
                elif item["type"] == "replace_subscriptions":
                    st.warning(
                        f"This will **remove all existing subscriptions** of "
                        f"`{item['target_queue_name']}` and replace them with the lines below."
                    )
                    st.code(item["rendered_lines"], language="yaml")
                elif item["type"] == "list_line":
                    st.caption("Adding after the last matching line in this list.")
                    st.code(item["rendered_lines"], language="yaml")
                else:
                    st.code(item["block_text"], language="yaml")

# --- Branch name / commit message -----------------------------------------

st.markdown("#### 🔧 Branch & commit")


def sanitize_branch_component(text):
    """
    Make a string safe to use inside a git branch name. Git branch names
    can't contain spaces or several special characters (parentheses,
    commas, colons, etc.) - template filenames like
    'Outbound_Queues(Release, FOE, Pick-Up)' aren't valid on their own,
    so strip anything not alphanumeric/dash/underscore/dot down to dashes.
    """
    cleaned = re.sub(r"[^A-Za-z0-9._-]+", "-", text)
    cleaned = re.sub(r"-{2,}", "-", cleaned).strip("-.")
    return cleaned or "queue"


queue_short_names = [item["name"].replace(".txt", "") for item in items]
safe_queue_names = [sanitize_branch_component(n) for n in queue_short_names]
run_suffix = datetime.datetime.now().strftime("%Y%m%d-%H%M%S")

if len(queue_short_names) == 1:
    default_branch_name = f"add-queue-{safe_queue_names[0]}-{store_code}-{region}-{run_suffix}".lower()
    default_commit_message = (
        f"Add {queue_short_names[0]} queue/subscriptions for store {store_code} ({region})"
    )
else:
    default_branch_name = f"add-queues-{store_code}-{region}-{run_suffix}".lower()
    default_commit_message = (
        f"Add {', '.join(queue_short_names)} queue/subscriptions for store {store_code} ({region})"
    )
default_branch_name = sanitize_branch_component(default_branch_name)

branch_name = st.text_input("Feature branch name (used in every repo involved)", value=default_branch_name)
st.caption("A timestamp is appended by default so re-running this tool never collides with an earlier, still-open branch/PR. Feel free to edit it.")
commit_message = st.text_input("Commit message", value=default_commit_message)

st.divider()


# --- Duplicate pre-check (reads the files straight from GitHub) ------------


def _norm(rel_path):
    """Config paths may use Windows backslashes; the server is Linux."""
    return rel_path.replace("\\", "/")


@st.cache_data(ttl=120, show_spinner=False)
def _fetch_file_cached(slug, path, ref, _token):
    # _token is deliberately excluded from the cache key.
    return github_api.fetch_repo_file(slug, path, ref, _token)


force_add = False
any_duplicates = False
unchecked = []
for (repo_slug, base_branch, remote), group_items in exec_groups.items():
    preview_dir = tempfile.mkdtemp(prefix="qtomate-preview-")
    try:
        for item in group_items:
            rel = _norm(item["repo_settings"]["yaml_relative_path"])
            dest = Path(preview_dir) / rel
            if dest.exists():
                continue
            data = _fetch_file_cached(repo_slug, rel, base_branch, TOKEN)
            if data is None:
                unchecked.append(rel)
                continue
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.write_bytes(data)
        dups = git_ops.find_duplicates_multi(
            preview_dir,
            [{**item, "yaml_relative_path": _norm(item["repo_settings"]["yaml_relative_path"])}
             for item in group_items],
        )
    finally:
        shutil.rmtree(preview_dir, ignore_errors=True)
    if dups:
        any_duplicates = True
        count_label = "1 entry" if len(dups) == 1 else f"{len(dups)} entries"
        st.warning(
            f"⚠️ In `{repo_slug}`, {count_label} already exist:\n\n"
            + "\n".join(f"- `{n}`" for n in dups)
        )

if unchecked:
    st.caption(
        "Couldn't pre-check for existing entries in: " + ", ".join(f"`{u}`" for u in sorted(set(unchecked)))
        + ". They are checked again when you press Execute."
    )

if any_duplicates:
    force_add = st.checkbox(
        "Add anyway (skip duplicate check, applies to all repos in this run)", key="force_add"
    )
else:
    with st.expander("Advanced"):
        force_add = st.checkbox(
            "Skip the duplicate check (add even if entries already exist)", key="force_add"
        )

# --- Confirm destructive "replace subscriptions" items ---------------------

replace_items = [item for item in items if item["type"] == "replace_subscriptions"]
confirm_replace = True
if replace_items:
    queue_list = ", ".join(f"`{item['target_queue_name']}`" for item in replace_items)
    st.warning(
        f"⚠️ This run will **remove and replace** all existing subscriptions for: "
        f"{queue_list}. Review the preview above carefully."
    )
    confirm_replace = st.checkbox(
        "I understand this will delete the existing subscriptions listed above"
    )

# --- Execute ---------------------------------------------------------------

execute_clicked = st.button(
    "🚀 Execute", type="primary", use_container_width=True,
    disabled=bool(replace_items) and not confirm_replace,
)

if execute_clicked:
    overall_success = True
    identity = github_api.commit_identity(USER)

    for (repo_slug, base_branch, remote), group_items in exec_groups.items():

        with st.status(f"📁 {repo_slug}", expanded=True) as status:

            def log(msg, _status=status):
                _status.write(github_api.redact(msg, [TOKEN]))

            # Build the plain item dicts run_full_workflow expects
            workflow_items = []
            for item in group_items:
                yaml_relative_path = _norm(item["repo_settings"]["yaml_relative_path"])
                rs = item["repo_settings"]
                if item["type"] == "subscription":
                    workflow_items.append({
                        "type": "subscription",
                        "yaml_relative_path": yaml_relative_path,
                        "target_queue_name": item["target_queue_name"],
                        "rendered_lines": item["rendered_lines"],
                        "template_body": item["template_body"],
                        "sort_by_store": rs.get("sort_by_store", False),
                        "new_store": store_code,
                    })
                elif item["type"] == "replace_subscriptions":
                    workflow_items.append({
                        "type": "replace_subscriptions",
                        "yaml_relative_path": yaml_relative_path,
                        "target_queue_name": item["target_queue_name"],
                        "rendered_lines": item["rendered_lines"],
                    })
                elif item["type"] == "list_line":
                    workflow_items.append({
                        "type": "list_line",
                        "yaml_relative_path": yaml_relative_path,
                        "template_body": item["template_body"],
                        "rendered_lines": item["rendered_lines"],
                        "sort_by_store": rs.get("sort_by_store", False),
                        "new_store": store_code,
                    })
                else:
                    workflow_items.append({
                        "type": "queue",
                        "yaml_relative_path": yaml_relative_path,
                        "template_text": item["template_text"],
                        "block_text": item["block_text"],
                        "blank_line_separator": rs.get("blank_line_separator", True),
                        "sort_by_store": rs.get("sort_by_store", False),
                        "new_store": store_code,
                    })

            work_root = tempfile.mkdtemp(prefix="qtomate-")
            try:
                log(f"Cloning {repo_slug} (branch '{base_branch}')...")
                clone_dir = github_api.clone_repo(
                    repo_slug, base_branch, Path(work_root) / "repo", TOKEN, identity
                )
                with git_ops.git_environment(github_api.git_auth_env(TOKEN)):
                    git_ops.run_full_workflow(
                        repo_path=str(clone_dir),
                        remote=remote,
                        base_branch=base_branch,
                        branch_name=branch_name,
                        items=workflow_items,
                        commit_message=commit_message,
                        log=log,
                        force=force_add,
                    )
                status.update(label=f"✅ Pushed to {repo_slug}", state="complete")
                st.success(
                    f"Pushed branch **{branch_name}** to `{repo_slug}`. "
                    f"[Open a pull request](https://github.com/{repo_slug}/pull/new/{branch_name})."
                )
            except git_ops.DuplicateEntryError as e:
                overall_success = False
                status.update(label=f"⚠️ Duplicate entries in {repo_slug}", state="error")
                st.error(github_api.redact(str(e), [TOKEN]))
            except (git_ops.GitOpsError, github_api.GitHubError) as e:
                overall_success = False
                status.update(label=f"❌ Failed for {repo_slug}", state="error")
                st.error(github_api.redact(str(e), [TOKEN]))
            except Exception as e:  # last resort - never show a raw traceback with credentials
                overall_success = False
                status.update(label=f"❌ Unexpected error for {repo_slug}", state="error")
                st.error(github_api.redact(f"{type(e).__name__}: {e}", [TOKEN]))
            finally:
                shutil.rmtree(work_root, ignore_errors=True)

    if overall_success:
        st.balloons()

st.markdown('<footer class="qtomate-footer">🍅 Q-Tomate &middot; by Satyam</footer>', unsafe_allow_html=True)
