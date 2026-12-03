from uuid import uuid4

from django import forms

from .models import FeedbackComment, FeedbackPost


class PostForm(forms.ModelForm):
    submission_key = forms.UUIDField(initial=uuid4, required=False, widget=forms.HiddenInput)

    class Meta:
        model = FeedbackPost
        fields = ["kind", "title", "body"]
        widgets = {"body": forms.Textarea(attrs={"rows": 6})}


class CommentForm(forms.ModelForm):
    submission_key = forms.UUIDField(initial=uuid4, required=False, widget=forms.HiddenInput)

    class Meta:
        model = FeedbackComment
        fields = ["body"]
        widgets = {"body": forms.Textarea(attrs={"rows": 3})}
