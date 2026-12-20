import pytest

from src import db
from src.config import Answers, AnswerRule, AppConfig, Profile, Role, load_yaml


@pytest.fixture
def prof() -> Profile:
    return Profile(
        name="Asha Kumar", email="asha.jobs@gmail.com", phone="+91 90000 00000", location="Bengaluru, India",
        linkedin="https://linkedin.com/in/asha", summary="Backend engineer with 3 years building Python APIs.",
        total_experience_years=3.0, target_titles=["Backend Engineer", "Python Developer"],
        skills=["Python", "Django", "PostgreSQL", "AWS", "Docker", "REST APIs", "Kafka", "SQL"],
        experience=[Role(company="Acme", title="Software Engineer", start="2022-01",
                         bullets=["Built Django REST APIs serving 2M requests/day.", "Cut AWS costs by 30% with Docker."])],
    )


@pytest.fixture
def cfg() -> AppConfig:
    return AppConfig.model_validate({"search": {"keywords": ["Backend Engineer"]}})


@pytest.fixture
def answers() -> Answers:
    return Answers.model_validate(load_yaml("answers.yaml"))


@pytest.fixture
def memdb(tmp_path):
    db.init_db(tmp_path / "test.db")
    yield db
    db.db.close()


__all__ = ["AnswerRule"]
