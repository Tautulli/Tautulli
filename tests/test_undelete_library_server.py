"""The Restore button on the edit library page restores only that library."""

import re

from tests.test_archive_users import library, seeded, web_pages  # noqa: F401


def restore_request(dialog):
    handler = re.search(r"\$\('#undelete-library'\).*?confirmAjaxCall\(url, msg, \{(.*?)\}", dialog, re.S)
    return dict(re.findall(r"(\w+): '([^']*)'", handler.group(1)))


def test_edit_page_restore_leaves_another_servers_library_deleted(web_pages, seeded):
    # The row id differs from the section_id, so the request must send the row id.
    seeded.action("UPDATE library_sections SET id = 7")
    # A library from an old Plex server has the same section_id.
    seeded.action("INSERT INTO library_sections (server_id, section_id, section_name, section_type) "
                  "VALUES ('old', 1, 'Mixed', 'movie')")
    seeded.action("UPDATE library_sections SET deleted_section = 1")

    params = restore_request(web_pages.edit_library_dialog(section_id="1"))

    assert web_pages.undelete_library(**params)["result"] == "success"
    assert seeded.select("SELECT server_id FROM library_sections WHERE deleted_section = 1") == [
        {"server_id": "old"}]
