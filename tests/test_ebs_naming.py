from core.ebs_naming import branch_ref, pull_ref


class TestRefs:
    def test_pull_ref_atomgit(self):
        assert pull_ref("atomgit", "12") == "refs/merge-requests/12/head"

    def test_pull_ref_github(self):
        assert pull_ref("github", "12") == "refs/pull/12/head"

    def test_pull_ref_template(self):
        assert pull_ref("atomgit", "12", "refs/custom/{pr}") == "refs/custom/12"

    def test_branch_ref(self):
        assert branch_ref("openEuler-24.03-LTS") == (
            "refs/heads/openEuler-24.03-LTS"
        )
        assert branch_ref("refs/heads/master") == "refs/heads/master"
