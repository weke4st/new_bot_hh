from urllib.parse import parse_qs, urlsplit

import pytest

from app.hh.parser import build_search_url, is_vacancy_relevant


@pytest.mark.parametrize(("query", "title"), [
    ("бухгалтер, курьер", "Главный бухгалтер"),
    ("бухгалтер, курьер", "Курьер на автомобиле"),
    ("графический дизайнер", "Senior Graphic Designer"),
    ("учитель английского языка", "Преподаватель английского языка"),
    ("менеджер по продажам", "Старший менеджер по продажам B2B"),
    ("слесарь", "Слесарь-ремонтник"),
    ("1С программист", "1С-программист"),
    ("стажёр", "Стажер в отдел продаж"),
    ("C++ разработчик", "C++ разработчик (Middle)"),
    ("SRE", "Senior Site Reliability Engineer"),
    ("DevOps, SRE", "DevOps-инженер"),
    ("QA", "Инженер по тестированию"),
    ("юрист", "Юрист в строительную компанию"),
])
def test_role_match(query, title):
    assert is_vacancy_relevant(title, query)[0]


@pytest.mark.parametrize(("query", "title"), [
    ("водитель автомобиля", "Водитель погрузчика"),
    ("DevOps", "SRE"),
    ("SRE", "DevOps Engineer"),
    ("DevOps", "Администратор Linux / Docker"),
    ("DevOps", "DevSecOps Engineer"),
    ("Java", "JavaScript Developer"),
    ("C", "C++ developer"),
    ("C", "C# developer"),
    ("QA", "AQA engineer"),
    ("backend", "Frontend Developer"),
    ("менеджер по продажам", "Менеджер по закупкам"),
    ("аналитик данных, бухгалтер", "Администратор баз данных"),
    ("водитель", "Руководитель отдела"),
    ("бухгалтер", "Помощник бухгалтера"),
    (" , , ", "Разработчик"),
])
def test_unrelated_titles(query, title):
    assert not is_vacancy_relevant(title, query)[0]


def test_search_uses_same_roles_as_screening():
    query = " Бухгалтер, ,менеджер по продажам, SRE "
    params = parse_qs(urlsplit(build_search_url(query)).query)
    assert params["search_field"] == ["name"]
    assert '"менеджер по продажам"' in params["text"][0]
    for variant in params["text"][0].split(" OR "):
        assert is_vacancy_relevant(variant.strip('"'), query)[0]
    with pytest.raises(ValueError):
        build_search_url(", ")
