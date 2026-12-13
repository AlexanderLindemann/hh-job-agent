"""
llm_modules.py
Архитектурные модули нейросетевого взаимодействия в проекте:
1. VacancyMatchingModule [Модуль соответствия] — оценка вакансий и резюме соискателя
2. ChatDialogModule [Модуль диалогов] — анализ переписок, сообщений и интентов работодателей
3. FollowupReminderModule [Модуль напоминаний] — генерация персональных follow-up напоминаний
4. ScreeningQuestionModule [Модуль опросов] — ответы на вопросы и опросы работодателей при отклике
"""
from typing import Dict, Any, Optional, List

class VacancyMatchingModule:
    """Модуль соответствия: оценка вакансии и резюме соискателя строго через LLM."""
    name: str = "Модуль соответствия"
    code: str = "matching"
    task_id: str = "vacancy_matching"

    def analyze(self, client, model_name: str, vacancy_title: str, company_name: str, vacancy_text: str, resume_text: str) -> Dict[str, Any]:
        from core import llm
        return llm.analyze_vacancy(
            client=client,
            model_name=model_name,
            vacancy_title=vacancy_title,
            company_name=company_name,
            vacancy_text=vacancy_text,
            resume_text=resume_text
        )

    def analyze_linkedin(self, client, model_name: str, vacancy_title: str, company_name: str, vacancy_text: str, resume_text: str, candidate_cfg=None) -> Dict[str, Any]:
        from core import llm
        return llm.analyze_linkedin_vacancy(
            client=client,
            model_name=model_name,
            vacancy_title=vacancy_title,
            company_name=company_name,
            vacancy_text=vacancy_text,
            resume_text=resume_text,
            candidate_cfg=candidate_cfg
        )

class ChatDialogModule:
    """Модуль диалогов: анализ сообщений, определение интентов и генерация ответов в чатах hh.ru."""
    name: str = "Модуль диалогов"
    code: str = "dialog"
    task_id: str = "hh_chat_analysis"

    def analyze_and_reply(self, client, model_name: str, vacancy_title: str, company: str, incoming_messages_text: str, full_chat_text: str = "", resume_text: str = "", qa_cfg=None, candidate_cfg=None, available_options=None) -> Dict[str, Any]:
        from core import llm
        return llm.analyze_and_reply_hh_chat(
            client=client,
            model_name=model_name,
            vacancy_title=vacancy_title,
            company=company,
            incoming_messages_text=incoming_messages_text,
            full_chat_text=full_chat_text,
            resume_text=resume_text,
            qa_cfg=qa_cfg,
            candidate_cfg=candidate_cfg,
            available_options=available_options
        )

    def analyze_history(self, client, model_name: str, chat_history_text: str, vacancy_title: str = "", company: str = "", qa_cfg=None, candidate_cfg=None) -> Dict[str, Any]:
        from core import llm
        return llm.analyze_recruiter_chat_history(
            client=client,
            model_name=model_name,
            chat_history_text=chat_history_text,
            vacancy_title=vacancy_title,
            company=company,
            qa_cfg=qa_cfg,
            candidate_cfg=candidate_cfg
        )

class FollowupReminderModule:
    """Модуль напоминаний: генерация персонализированных follow-up напоминаний."""
    name: str = "Модуль напоминаний"
    code: str = "reminder"
    task_id: str = "generate_followup_reminder"

    def generate(self, client, model_name: str, vacancy_title: str, company: str, days_elapsed: int = 7) -> str:
        from core import llm
        return llm.generate_followup_reminder(
            client=client,
            model_name=model_name,
            vacancy_title=vacancy_title,
            company=company,
            days_elapsed=days_elapsed
        )

class ScreeningQuestionModule:
    """Модуль опросов: ответы на вопросы работодателей, заполнение анкет и валидация."""
    name: str = "Модуль опросов"
    code: str = "screening"
    task_id: str = "screening_questions"

    def answer_question(self, client, model_name: str, question_text: str, resume_text: str = "", qa_cfg=None, target_query=None, lang: str = "ru", options: list = None, input_type: str = "text") -> Dict[str, Any]:
        from core import llm
        return llm.answer_screening_question(
            client=client,
            model_name=model_name,
            question_text=question_text,
            resume_text=resume_text,
            qa_cfg=qa_cfg,
            target_query=target_query,
            lang=lang,
            options=options,
            input_type=input_type
        )

    def pick_options(self, client, model_name: str, question_text: str, options: list, resume_text: str = "", qa_cfg=None, lang: str = "ru") -> List[str]:
        from core import llm
        return llm.pick_checkbox_options(
            client=client,
            model_name=model_name,
            question_text=question_text,
            options=options,
            resume_text=resume_text,
            qa_cfg=qa_cfg,
            lang=lang
        )

    def fix_answer(self, client, model_name: str, question_text: str, current_answer: str, resume_text: str = "", qa_cfg=None) -> str:
        from core import llm
        return llm.fix_single_questionnaire_answer(
            client=client,
            model_name=model_name,
            question_text=question_text,
            current_answer=current_answer,
            resume_text=resume_text,
            qa_cfg=qa_cfg
        )

    def validate_answers(self, client, model_name: str, qa_list: list, resume_text: str = "", qa_cfg=None) -> list:
        from core import llm
        return llm.validate_questionnaire_answers(
            client=client,
            model_name=model_name,
            qa_list=qa_list,
            resume_text=resume_text,
            qa_cfg=qa_cfg
        )

class ContactExtractionModule:
    """Модуль контактов: извлечение контактов рекрутера, ссылок и определение пейволла через LLM."""
    name: str = "Модуль контактов"
    code: str = "contacts"
    task_id: str = "extract_contacts"

matching_module = VacancyMatchingModule()
dialog_module = ChatDialogModule()
reminder_module = FollowupReminderModule()
screening_module = ScreeningQuestionModule()
contacts_module = ContactExtractionModule()

LLM_MODULES = {
    "matching": matching_module,
    "dialog": dialog_module,
    "reminder": reminder_module,
    "screening": screening_module,
    "contacts": contacts_module,
}

def get_module(code_or_name: str):
    key = (code_or_name or "").lower().strip()
    for m in LLM_MODULES.values():
        if key in [m.code, m.name.lower(), m.task_id.lower()]:
            return m
    return None
