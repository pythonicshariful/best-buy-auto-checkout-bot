"""Checkout task state machine.

Every task walks these states in order. Payment states never auto-retry:
a retry after PAYPAL_CONFIRM could place a duplicate order.
"""
from __future__ import annotations

from enum import Enum


class TaskState(str, Enum):
    CREATED = "CREATED"
    PROXY_ASSIGNED = "PROXY_ASSIGNED"
    SESSION_RESTORED = "SESSION_RESTORED"
    LOGIN_CHECK = "LOGIN_CHECK"
    QUEUE_WAIT = "QUEUE_WAIT"
    ADD_TO_CART = "ADD_TO_CART"
    CART_VERIFY = "CART_VERIFY"
    CHECKOUT = "CHECKOUT"
    ADDRESS = "ADDRESS"
    TWO_FA_WAIT = "2FA_WAIT"
    PAYPAL_REDIRECT = "PAYPAL_REDIRECT"
    PAYPAL_CONFIRM = "PAYPAL_CONFIRM"
    ORDER_VERIFY = "ORDER_VERIFY"
    SUCCESS = "SUCCESS"
    FAILED = "FAILED"
    NEEDS_MANUAL = "NEEDS_MANUAL"
    CANCELLED = "CANCELLED"


TERMINAL_STATES = {TaskState.SUCCESS, TaskState.FAILED, TaskState.CANCELLED}

# States from which a task may be retried as a brand-new task.
RETRYABLE_STATES = {TaskState.FAILED}

_FORWARD: dict[TaskState, set[TaskState]] = {
    TaskState.CREATED: {TaskState.PROXY_ASSIGNED},
    TaskState.PROXY_ASSIGNED: {TaskState.SESSION_RESTORED},
    TaskState.SESSION_RESTORED: {TaskState.LOGIN_CHECK},
    TaskState.LOGIN_CHECK: {TaskState.QUEUE_WAIT, TaskState.ADD_TO_CART},
    TaskState.QUEUE_WAIT: {TaskState.ADD_TO_CART, TaskState.LOGIN_CHECK},
    TaskState.ADD_TO_CART: {TaskState.CART_VERIFY},
    TaskState.CART_VERIFY: {TaskState.CHECKOUT},
    TaskState.CHECKOUT: {TaskState.ADDRESS, TaskState.TWO_FA_WAIT},
    TaskState.ADDRESS: {TaskState.TWO_FA_WAIT, TaskState.PAYPAL_REDIRECT},
    TaskState.TWO_FA_WAIT: {TaskState.CHECKOUT, TaskState.PAYPAL_REDIRECT},
    TaskState.PAYPAL_REDIRECT: {TaskState.PAYPAL_CONFIRM},
    TaskState.PAYPAL_CONFIRM: {TaskState.ORDER_VERIFY},
    TaskState.ORDER_VERIFY: {TaskState.SUCCESS},
    TaskState.NEEDS_MANUAL: {TaskState.LOGIN_CHECK, TaskState.CHECKOUT,
                             TaskState.PAYPAL_CONFIRM, TaskState.FAILED},
}

# Any non-terminal state may fail, need a human, or be cancelled.
for _state in TaskState:
    if _state not in TERMINAL_STATES:
        _FORWARD.setdefault(_state, set()).update(
            {TaskState.FAILED, TaskState.NEEDS_MANUAL, TaskState.CANCELLED}
        )

TRANSITIONS = _FORWARD


class InvalidTransition(Exception):
    pass


def can_transition(current: TaskState, target: TaskState) -> bool:
    return target in TRANSITIONS.get(current, set())


def transition(current: TaskState, target: TaskState) -> TaskState:
    if not can_transition(current, target):
        raise InvalidTransition(f"{current.value} -> {target.value} is not allowed")
    return target
