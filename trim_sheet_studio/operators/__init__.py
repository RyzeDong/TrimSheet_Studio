# -*- coding: utf-8 -*-
"""Operators package."""


def evaluated_active_object(context):
    # F9 may restore a mesh before evaluating its world transform, particularly
    # when a material slot was first added during the previous execution.
    context.view_layer.update()
    return context.active_object
