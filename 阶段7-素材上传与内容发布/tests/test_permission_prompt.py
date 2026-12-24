from pathlib import Path
from itertools import count
import sys
import unittest
import xml.etree.ElementTree as ET
from types import SimpleNamespace
from unittest.mock import Mock, call, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
import publish_batch
from test_link_email_prompt import email_prompt, home
from test_pipeline_publish import VerificationUI, short_polling


def contacts_prompt(package="tiktok", deny="Don't allow", parent_button=False):
    tree = ET.fromstring('<hierarchy><node package="tiktok" text="Home" />'
                         '<node package="tiktok" text="Create" /><node package="tiktok" text="Profile" />'
                         '<node /></hierarchy>')
    modal = tree[-1]
    modal.set("package", package)
    ET.SubElement(modal, "node", package=package,
                  text="TikTok is more fun with friends. By syncing your phone contacts, "
                       "you can find and get discovered by people you know.")
    for text, bounds in ((deny, "[80,770][360,866]"), ("OK", "[361,770][640,866]")):
        button = ET.SubElement(modal, "node", package=package, text="" if parent_button else text,
                               clickable="true", enabled="true", bounds=bounds)
        if parent_button:
            ET.SubElement(button, "node", package=package, text=text, clickable="false")
    return tree


def facebook_prompt(deny="Don't allow", parent_button=False):
    tree = contacts_prompt(deny=deny, parent_button=parent_button)
    tree[-1][0].set("text", "Give TikTok access to your Facebook friends list and email? "
                           "This will be used to improve your experience, including connecting you with "
                           "friends and personalizing your ads. Learn more in the Help Center")
    return tree


class PermissionPromptTests(unittest.TestCase):
    def test_facebook_denial_returns_refreshed_page(self):
        for deny in ("Don't allow", "Don’t allow"):
            for parent_button in (False, True):
                with self.subTest(deny=deny, parent_button=parent_button):
                    prompt = facebook_prompt(deny, parent_button)
                    refreshed = ET.fromstring('<hierarchy><node package="tiktok" text="editor" /></hierarchy>')
                    state = {"tree": prompt}
                    def click(node):
                        state["tree"] = refreshed
                    ui = SimpleNamespace(dump=lambda: state["tree"], click=Mock(side_effect=click))
                    with patch.object(publish_batch, "wait_for", side_effect=lambda check, *_a, **_kw: check()):
                        self.assertIs(publish_batch.PublishUI(ui, "tiktok").dump(), refreshed)
                    ui.click.assert_called_once_with(prompt[-1][1])

    def test_facebook_denial_is_limited_to_its_exact_dialog(self):
        for kind in ("unrelated", "foreign", "disabled_background", "valid_background"):
            with self.subTest(kind=kind):
                prompt = facebook_prompt()
                button = prompt[-1][1]
                if kind == "unrelated":
                    prompt[-1][0].set("text", "Facebook access would improve your experience")
                elif kind == "foreign":
                    for node in prompt[-1].iter("node"):
                        node.set("package", "other")
                elif kind == "disabled_background":
                    button.set("enabled", "false")
                if kind.endswith("background"):
                    ET.SubElement(prompt, "node", package="tiktok", text="Don't allow", clickable="true",
                                  enabled="true", bounds="[0,0][50,50]")
                ui = SimpleNamespace(click=Mock())
                try:
                    publish_batch.click_reject_permission(ui, prompt, "tiktok")
                except ValueError:
                    pass
                if kind == "valid_background":
                    ui.click.assert_called_once_with(button)
                else:
                    ui.click.assert_not_called()

    def test_three_dialogs_share_budget_and_persistent_facebook_is_not_reclicked(self):
        for persistent in (False, True):
            with self.subTest(persistent=persistent):
                email, email_button = email_prompt()
                contacts, facebook = contacts_prompt(), facebook_prompt()
                normal = ET.fromstring('<hierarchy><node package="tiktok" text="Home" /></hierarchy>')
                state = {"tree": email}
                def click(node):
                    if node is email_button:
                        state["tree"] = contacts
                    elif node is contacts[-1][1]:
                        state["tree"] = facebook
                    elif not persistent:
                        state["tree"] = normal
                ui = SimpleNamespace(dump=Mock(side_effect=lambda: state["tree"]), click=Mock(side_effect=click))
                reader = publish_batch.PublishUI(ui, "tiktok")
                ticks = count(step=0.25)
                with (patch.object(publish_batch.time, "monotonic", side_effect=ticks),
                      patch.object(publish_batch.time, "sleep")):
                    if persistent:
                        with self.assertRaises(ValueError):
                            reader.dump()
                    else:
                        self.assertIs(reader.dump(), normal)
                self.assertEqual(ui.click.call_args_list,
                                 [call(email_button), call(contacts[-1][1]), call(facebook[-1][1])])
                self.assertLessEqual(ui.dump.call_count, 15)

    def test_link_email_then_contacts_are_dismissed_before_returning_page(self):
        email, email_button = email_prompt()
        contacts = contacts_prompt(deny="Don’t allow", parent_button=True)
        home = ET.fromstring('<hierarchy><node package="tiktok" text="Home" />'
                             '<node package="tiktok" text="Create" /><node package="tiktok" text="Profile" /></hierarchy>')
        state = {"tree": email}
        def click(node):
            state["tree"] = contacts if node is email_button else home
        ui = SimpleNamespace(dump=lambda: state["tree"], click=Mock(side_effect=click))
        with (patch.object(publish_batch.time, "monotonic", side_effect=count(step=0.1)),
              patch.object(publish_batch.time, "sleep")):
            self.assertIs(publish_batch.PublishUI(ui, "tiktok").dump(), home)
        self.assertEqual(ui.click.call_args_list, [call(email_button), call(contacts[-1][1])])

    def test_chained_persistent_contacts_retries_only_contacts(self):
        email, email_button = email_prompt()
        contacts = contacts_prompt()
        state = {"tree": email}
        def click(node):
            if node is email_button:
                state["tree"] = contacts
        ui = SimpleNamespace(dump=Mock(side_effect=lambda: state["tree"]), click=Mock(side_effect=click))
        with (patch.object(publish_batch.time, "monotonic", side_effect=count(step=0.5)),
              patch.object(publish_batch.time, "sleep")):
            with self.assertRaises(ValueError):
                publish_batch.PublishUI(ui, "tiktok").dump()
        self.assertEqual(ui.click.call_args_list, [call(email_button)] + [call(contacts[-1][1])] * 3)
        self.assertLessEqual(ui.dump.call_count, 12)

    def test_contacts_prompt_only_clicks_unique_enabled_tiktok_denial(self):
        for deny in ("Don't allow", "Don’t allow"):
            tree = contacts_prompt(deny=deny)
            ui = SimpleNamespace(click=Mock())
            self.assertTrue(publish_batch.click_reject_permission(ui, tree, "tiktok"))
            ui.click.assert_called_once_with(tree[-1][1])
        for kind in ("other_app", "unknown_prompt", "disabled", "duplicate"):
            tree = contacts_prompt()
            if kind == "other_app":
                for node in tree[-1].iter("node"):
                    node.set("package", "other.app")
            elif kind == "unknown_prompt":
                tree[-1][0].set("text", "Unknown permission")
            elif kind == "disabled":
                tree[-1][1].set("enabled", "false")
            else:
                ET.SubElement(tree[-1], "node", {**tree[-1][1].attrib, "bounds": "[0,0][50,50]"})
            ui = SimpleNamespace(click=Mock())
            try:
                self.assertFalse(publish_batch.click_reject_permission(ui, tree, "tiktok"))
            except ValueError:
                pass
            ui.click.assert_not_called()

    def test_notification_permission_still_denied(self):
        tree = ET.fromstring('<hierarchy><node package="com.android.permissioncontroller" />'
                             '<node package="com.android.permissioncontroller" text="Don\'t allow" '
                             'clickable="true" enabled="true" /></hierarchy>')
        tree[0].set("text", "Allow TikTok to send you notifications?")
        ui = SimpleNamespace(click=Mock())
        self.assertTrue(publish_batch.click_reject_permission(ui, tree, "tiktok"))
        ui.click.assert_called_once_with(tree[1])

    def test_startup_and_recovery_deny_contacts_before_accepting_home(self):
        home = ET.fromstring('<hierarchy><node package="tiktok" text="Home" />'
                             '<node package="tiktok" text="Create" />'
                             '<node package="tiktok" text="Profile" /></hierarchy>')
        launcher = ET.fromstring('<hierarchy><node package="android.launcher" /></hierarchy>')
        for recovering in (False, True):
            prompt = contacts_prompt()
            state = {"tree": launcher if recovering else prompt}
            ui = SimpleNamespace(dump=lambda: state["tree"],
                                 click=Mock(side_effect=lambda _node: state.update(tree=home)),
                                 call=Mock(side_effect=lambda *_args: state.update(tree=prompt)))
            with (patch.object(publish_batch.time, "sleep"),
                  patch.object(publish_batch, "wait_for", side_effect=lambda check, *_a, **_kw: check())):
                if recovering:
                    self.assertEqual(publish_batch.recover_publish(ui, "tiktok", 0, "launch"),
                                     ("home", 1))
                else:
                    publish_batch.open_home(ui, "tiktok")
            ui.click.assert_called_once_with(prompt[-1][1])
            ui.call.assert_called_once_with("activity/start", {"package_name": "tiktok"})

    def test_shared_reader_denies_both_apostrophes_and_clickable_parent_then_refreshes(self):
        for deny in ("Don't allow", "Don’t allow"):
            for parent_button in (False, True):
                with self.subTest(deny=deny, parent_button=parent_button):
                    prompt = contacts_prompt(deny=deny, parent_button=parent_button)
                    refreshed = ET.fromstring('<hierarchy><node package="tiktok" resource-id="tiktok:id/o2w" /></hierarchy>')
                    state = {"tree": prompt}
                    ui = SimpleNamespace(dump=lambda: state["tree"],
                                         click=Mock(side_effect=lambda _node: state.update(tree=refreshed)))
                    self.assertIs(publish_batch.PublishUI(ui, "tiktok").dump(), refreshed)
                    ui.click.assert_called_once_with(prompt[-1][1])

    def test_background_denial_or_other_app_cannot_replace_dialog_control(self):
        for kind in ("disabled", "foreign", "unrelated", "background"):
            with self.subTest(kind=kind):
                prompt = contacts_prompt()
                if kind == "disabled":
                    prompt[-1][1].set("enabled", "false")
                elif kind == "foreign":
                    for node in prompt[-1].iter("node"):
                        node.set("package", "other")
                elif kind == "unrelated":
                    prompt[-1][0].set("text", "A different dialog about syncing your contacts")
                if kind in {"disabled", "background"}:
                    ET.SubElement(prompt, "node", package="tiktok", text="Don't allow", clickable="true",
                                  enabled="true", bounds="[0,0][50,50]")
                refreshed = ET.fromstring('<hierarchy><node package="tiktok" /></hierarchy>')
                state = {"tree": prompt}
                ui = SimpleNamespace(dump=lambda: state["tree"],
                                     click=Mock(side_effect=lambda _node: state.update(tree=refreshed)))
                try:
                    publish_batch.PublishUI(ui, "tiktok").dump()
                except ValueError:
                    pass
                if kind == "background":
                    ui.click.assert_called_once_with(prompt[-2][1])
                else:
                    ui.click.assert_not_called()

    def test_persistent_contacts_dialog_limits_retries_across_reads(self):
        prompt = contacts_prompt()
        ui = SimpleNamespace(dump=Mock(return_value=prompt), click=Mock())
        reader = publish_batch.PublishUI(ui, "tiktok")
        with (patch.object(publish_batch.time, "monotonic", side_effect=count()),
              patch.object(publish_batch.time, "sleep")):
            for _ in range(2):
                with self.assertRaises(ValueError):
                    reader.dump()
        self.assertEqual(ui.click.call_args_list, [call(prompt[-1][1])] * 3)
        self.assertLessEqual(ui.dump.call_count, 16)

    def test_contacts_retry_rechecks_current_dialog_and_never_clicks_stale_or_ambiguous_buttons(self):
        for outcome in ("moved", "gone", "duplicate"):
            for timeout in (False, True):
                with self.subTest(outcome=outcome, timeout=timeout), short_polling():
                    first = contacts_prompt()
                    stale = contacts_prompt()
                    latest = contacts_prompt(deny="Don’t allow", parent_button=True)
                    latest[-1][1].set("bounds", "[120,800][400,896]")
                    normal = home()
                    if outcome == "duplicate":
                        ET.SubElement(latest[-1], "node", package="tiktok", text="Don't allow",
                                      clickable="true", enabled="true", bounds="[40,600][300,700]")
                    state = {"tree": first}
                    def read():
                        tree = state["tree"]
                        if tree is stale:
                            state["tree"] = normal if outcome == "gone" else latest
                        return tree
                    def click(node):
                        if node is first[-1][1]:
                            state["tree"] = stale
                            if timeout:
                                raise publish_batch.requests.Timeout("拒绝响应未确认")
                        else:
                            state["tree"] = normal
                    ui = SimpleNamespace(dump=read, click=Mock(side_effect=click))
                    reader = publish_batch.PublishUI(ui, "tiktok")
                    if outcome == "duplicate":
                        with self.assertRaises(ValueError):
                            reader.dump()
                    else:
                        self.assertIs(reader.dump(), normal)
                    expected = [call(first[-1][1])]
                    if outcome == "moved":
                        expected.append(call(latest[-1][1]))
                    self.assertEqual(ui.click.call_args_list, expected)

    def test_contacts_after_post_never_resubmits_and_resumes_verification_only_after_dismissal(self):
        for persistent in (True, False):
            with self.subTest(persistent=persistent), short_polling():
                ui = VerificationUI()
                prompt = contacts_prompt(deny="Don’t allow")
                published = ui.pages["published"]
                ui.pages["published"] = prompt
                original_click = ui.click
                def click(node):
                    if node is not prompt[-1][1]:
                        return original_click(node)
                    ui.actions.append("deny")
                    if not persistent and ui.actions.count("deny") == 2:
                        ui.pages["published"] = published
                ui.click = click
                args = (ui, ui.pages["post"][-1], "tiktok", ui.photo, "caption")
                if persistent:
                    with self.assertRaises(ValueError):
                        publish_batch.submit_post(*args)
                    self.assertEqual(ui.actions, ["post", "deny", "deny", "deny"])
                else:
                    publish_batch.submit_post(*args)
                    self.assertEqual(ui.actions, ["post", "deny", "deny"])

    def test_shared_reader_dismisses_contacts_before_returning_current_page(self):
        for target in ("profile", "editor"):
            with self.subTest(target=target):
                prompt = contacts_prompt(deny="Don’t allow", parent_button=True)
                result = ET.fromstring('<hierarchy><node package="tiktok" text="Edit profile" />'
                                       '<node package="tiktok" text="@current_user" /></hierarchy>')
                if target == "editor":
                    result = ET.fromstring('<hierarchy><node package="tiktok" resource-id="tiktok:id/o2w" /></hierarchy>')
                state = {"tree": prompt}
                def click(node):
                    state["tree"] = result
                ui = SimpleNamespace(dump=lambda: state["tree"], click=Mock(side_effect=click))
                with patch.object(publish_batch, "wait_for", side_effect=lambda check, *_a, **_kw: check()):
                    self.assertIs(publish_batch.PublishUI(ui, "tiktok").dump(), result)
                ui.click.assert_called_once_with(prompt[-1][1])


if __name__ == "__main__":
    unittest.main()
