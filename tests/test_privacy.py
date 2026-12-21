"""The privacy check finds your own details in tracked files, by the private profile."""
import subprocess

from jobagent import privacy

CV = """name: Jane Q Public
contact:
  email: jane.public@mail.test
  phone: +65 8123 4567
  linkedin: linkedin.com/in/jane-q-public
"""
BANK = """name: {first: Jane, last: Q Public}
phone: {default: "+1 902-555-0147", Canada: "+1 902-555-0147"}
"""


def _repo(tmp_path, files):
    repo = tmp_path / "repo"
    repo.mkdir()
    subprocess.run(["git", "init", "-q"], cwd=repo, check=True)
    for name, text in files.items():
        (repo / name).write_text(text)
    subprocess.run(["git", "add", "."], cwd=repo, check=True)
    return repo


def _profile(tmp_path):
    prof = tmp_path / "profile"
    prof.mkdir()
    (prof / "cv_source.yaml").write_text(CV)
    (prof / "answers.yaml").write_text(BANK)
    return privacy.identifiers(prof)


def test_finds_name_phone_email_and_links(tmp_path):
    repo = _repo(tmp_path, {
        "a.py": 'NAME = "Jane Q Public"\nphone = "8123-4567"\n',
        "b.md": "mail jane.public@mail.test\nsee https://www.linkedin.com/in/jane-q-public\n",
        "c.txt": "applications/x/Jane_Q_Public_CV.pdf\nCanada: (902) 555 0147\n",
    })
    hits = privacy.scan(repo, _profile(tmp_path))
    assert {(f, label) for f, _, label in hits} == {
        ("a.py", "name"), ("a.py", "phone"), ("b.md", "name"), ("b.md", "email"), ("b.md", "linkedin"),
        ("c.txt", "name"), ("c.txt", "phone")}


def test_made_up_details_and_usernames_pass(tmp_path):
    repo = _repo(tmp_path, {
        "a.py": 'name = "Sam Doe"\nphone = "+1 555-010-0100"\nrepo = "JaneQPublic/AI-Job-Agent"\n',
    })
    assert privacy.scan(repo, _profile(tmp_path)) == []


def test_no_profile_means_nothing_to_check(tmp_path):
    assert privacy.identifiers(tmp_path) == {}
